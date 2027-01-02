"""The first real-money fill, 30 Dec 2026: three gaps the fakes hid, as red tests.

1. The bot sends its bracket stop with no ocaGroup/ocaType; the broker assigns both (a
   9-character group, type 3) and echoes them on the raw openOrder row. ib_async 2.1.0
   (wrapper.openOrder, known Trade) copies only permId, totalQuantity, lmtPrice, auxPrice,
   orderType and orderRef onto the cached order, so the cached stop never carries them.
   Risk: the first broker echo binds; a later change is UNKNOWN.
2. After a buy, SettledCashByDate is two ``date:amount`` entries joined by ``;``. Risk:
   the minimum across dates; a negative entry latches; a malformed schedule never grants
   a BUY.
3. reqAllOpenOrders sometimes never gets openOrderEnd (4 times in 6 h). ib_async leaves
   the timed-out "openOrders" future and results behind. Risk: fail closed, or one retry
   on a NEW physical connection only (no same-socket retry); a late End must never turn
   a partial read into a complete one.

Real-SDK facts are checked on the pinned ib_async wrapper (no network); the client tests
use MiniIB, whose openOrder handling follows those facts. Synthetic ids only.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import ib_types
from stock_agent.ibkr.bracket import Protection
from stock_agent.ibkr.settled_usd import NEGATIVE, PROVEN, REFUSED, spend_proof
from tests.ibkr_mini_fake import AccountValue, MiniIB
from tests.test_ibkr_equity import LIVE, _gateway_marker, connected, make, run  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _fill_parent, _leg, _s2_client, _send, s2  # noqa: F401 - fixture

real_sdk = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")

BROKER_OCA = "S00000009"          # synthetic, 9 characters as the broker's
COPIED = ("permId", "totalQuantity", "lmtPrice", "auxPrice", "orderType", "orderRef")


# ------------------------------------------------------------------ 1. broker-assigned OCA

def _bot_stop(Order):
    return Order(orderId=13, clientId=17, action="SELL", totalQuantity=2, orderType="STP", auxPrice=38.0,
                 tif="GTC", orderRef="sa-b-1-sl", account=LIVE, transmit=True, parentId=11)


def _broker_row(Order, **change):
    kw = dict(orderId=13, clientId=17, permId=900003, action="SELL", totalQuantity=2, orderType="STP",
              auxPrice=38.0, tif="GTC", orderRef="sa-b-1-sl", account=LIVE, parentId=11,
              ocaGroup=BROKER_OCA, ocaType=3)
    kw.update(change)
    return Order(**kw)


@real_sdk
def test_real_sdk_a_known_trade_takes_only_six_fields_from_the_raw_open_order():
    """The SDK fact behind gap 1 (ib_async wrapper.py, openOrder, known Trade)."""
    import ib_async
    from ib_async import Contract, Order, OrderState, OrderStatus, Trade

    ib = ib_async.IB()
    mine = _bot_stop(Order)
    trade = Trade(Contract(conId=1, symbol="SPYX", secType="STK"), mine, OrderStatus(orderId=13, status="PendingSubmit"))
    ib.wrapper.trades[ib.wrapper.orderKey(17, 13, 0)] = trade        # as IB.placeOrder caches it
    raw = _broker_row(Order, lmtPrice=1.5, tif="DAY", account="U0000002")
    ib.wrapper.openOrder(13, trade.contract, raw, OrderState(status="PreSubmitted"))
    assert trade.order is mine and raw is not mine
    assert all(getattr(mine, f) == getattr(raw, f) for f in COPIED)
    assert (mine.ocaGroup, mine.ocaType, mine.tif, mine.account) == ("", 0, "GTC", LIVE)


@real_sdk
def test_mini_fake_folds_a_raw_open_order_exactly_as_the_real_sdk():
    """Parity: the same raw row on the real wrapper and on MiniIB leaves equal cached orders."""
    import ib_async
    from ib_async import Contract, Order, OrderState, OrderStatus, Trade

    ib = ib_async.IB()
    real = Trade(Contract(conId=1, symbol="SPYX"), _bot_stop(Order), OrderStatus(orderId=13, status="PreSubmitted"))
    ib.wrapper.trades[ib.wrapper.orderKey(17, 13, 0)] = real
    mini = MiniIB()
    fake = Trade(Contract(conId=1, symbol="SPYX"), _bot_stop(Order), OrderStatus(orderId=13, status="PreSubmitted"))
    mini._trades.append(fake)
    for raw in (_broker_row(Order), _broker_row(Order, auxPrice=39.5, ocaGroup="S00000010", tif="DAY")):
        ib.wrapper.openOrder(13, real.contract, raw, OrderState(status="Inactive"))
        mini.wrapper.openOrder(13, fake.contract, _broker_row(Order, **{k: getattr(raw, k) for k in (
            "auxPrice", "ocaGroup", "tif")}), SimpleNamespace(status="Inactive"))
        assert vars(fake.order) == vars(real.order)
        assert fake.orderStatus.status == real.orderStatus.status == "PreSubmitted"


def test_mini_fake_broker_oca_is_on_the_raw_rows_only():
    from stock_agent.ibkr.ib_types import Order
    from tests.test_ibkr_equity import stock

    ib = MiniIB()
    ib.client_id, ib.bracket_oca_group = 17, BROKER_OCA
    p = Order(orderId=11, action="BUY", totalQuantity=2, orderType="LMT", lmtPrice=40.0, transmit=False)
    sl = Order(orderId=13, action="SELL", totalQuantity=2, orderType="STP", auxPrice=38.0, transmit=True)
    sl.parentId = 11
    ib.placeOrder(stock("SPYX"), p)
    t = ib.placeOrder(stock("SPYX"), sl)
    rows = []
    orig = ib.wrapper.openOrder
    ib.wrapper.openOrder = lambda oid, c, o, st: (rows.append((oid, o.ocaGroup, o.ocaType)), orig(oid, c, o, st))
    run(ib.reqAllOpenOrdersAsync())
    assert (13, BROKER_OCA, 3) in rows and (t.order.ocaGroup, t.order.ocaType) == ("", 0)


def test_with_no_broker_oca_echo_the_first_fill_is_protected(tmp_path, monkeypatch, s2):
    """Control: the same flow without the echo is protected on 314350df (isolates gap 1)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        await c.aclose()
    run(go())


def test_a_broker_assigned_oca_on_the_raw_stop_row_only_keeps_the_first_fill_protected(tmp_path, monkeypatch, s2):
    """Gap 1 as it happened live: no OCA sent, the broker's on the raw row, none cached."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = BROKER_OCA
        await _send(c)
        stop = _leg(ib, "-sl")
        assert (stop.order.ocaGroup, stop.order.ocaType) == ("", 0)
        assert (ib.wire_order(stop).ocaGroup, ib.wire_order(stop).ocaType) == (BROKER_OCA, 3)
        _fill_parent(ib, c)
        for _ in range(3):                                    # read after read
            p, why, latched = await c.bracket_check("SPYX")
            assert p == Protection.PROTECTED and not latched, why
        assert "bracket_unprotected" not in c.session.entry_blocks
        await c.aclose()
    run(go())


@pytest.mark.parametrize("change", [{"ocaGroup": "S00000010"}, {"ocaType": 1}, {"ocaGroup": ""}])
def test_the_first_broker_oca_echo_binds_and_a_later_change_is_unknown(tmp_path, monkeypatch, s2, change):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = BROKER_OCA
        await _send(c)
        _fill_parent(ib, c)
        p, why, _ = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED, why                 # the first echo binds
        w = ib.wire_order(_leg(ib, "-sl"))
        for k, v in change.items():
            setattr(w, k, v)                                  # the broker's row changes later
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched, why
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 2. two-date settled schedule

ACCT = "U0000001"
AT = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)      # 10:00 New York, same date in both zones
TODAY, NEXT = "20261230", "20261231"                          # INFERRED: today's entry first, then T+1


def _rows(wallet="1000.0000", total=f"{TODAY}:800.0000000", segment=f"{TODAY}:700.5000000"):
    return [SimpleNamespace(account=ACCT, tag=t, value=v, currency="USD") for t, v in (
        ("$LEDGER-CashBalance", wallet), ("SettledCashByDate", total), ("SettledCashByDate-S", segment))]


def _read(rows):
    return spend_proof(rows, account=ACCT, at=AT, source="multi")


@pytest.mark.parametrize("total,segment,want", [
    (f"{TODAY}:800.0000000;{NEXT}:300.0000000", f"{TODAY}:700.5000000;{NEXT}:250.2500000", D("250.25")),
    (f"{TODAY}:300.0000000;{NEXT}:800.0000000", f"{TODAY}:700.5000000;{NEXT}:900.0000000", D("300")),
    (f"{TODAY}:800.0000000;{NEXT}:300.0000000", f"{TODAY}:700.5000000", D("300")),
])
def test_a_two_date_schedule_is_proven_at_its_minimum_across_dates(total, segment, want):
    p = _read(_rows(total=total, segment=segment))
    assert (p.state, p.settled) == (PROVEN, want), p.reason


@pytest.mark.parametrize("total", [f"{TODAY}:800.0000000;{NEXT}:-50.0000000", f"{TODAY}:-1.0000000;{NEXT}:800.0000000"])
def test_a_negative_entry_on_any_date_is_proven_negative(total):
    p = _read(_rows(total=total, segment=total))
    assert p.state == NEGATIVE and p.settled is not None and p.settled < 0, p.reason


@pytest.mark.parametrize("raw", [
    f"{TODAY}:800.0000000;",
    f"{TODAY}:800.0000000; {NEXT}:300.0000000",
    f"{TODAY}:800.0000000;;{NEXT}:300.0000000",
    f"{TODAY}:800.0000000,{NEXT}:300.0000000",
    f"{TODAY}:800.0000000;{NEXT}:",
    f"{TODAY}:800.0000000;{NEXT}:300",
    f"{TODAY}:800.0000000;x",
    f"{TODAY}:800.0000000;20261332:300.0000000",
    f";{TODAY}:800.0000000",
])
def test_a_malformed_multi_entry_schedule_never_grants_a_buy(raw):
    for total, segment in ((raw, f"{TODAY}:700.5000000"), (f"{TODAY}:700.5000000", raw)):
        assert _read(_rows(total=total, segment=segment)).state == REFUSED


DAY, DAY2 = "20261124", "20261125"         # MiniIB's NOW (15:00 UTC = 10:00 New York), then T+1


def _multi(settled, settled_s=None):
    return [AccountValue(LIVE, "$LEDGER-CashBalance", "10000.0000", "USD"),
            AccountValue(LIVE, "SettledCashByDate", settled, "USD"),
            AccountValue(LIVE, "SettledCashByDate-S", settled if settled_s is None else settled_s, "USD")]


def test_after_a_buy_the_two_date_schedule_keeps_the_permit():
    async def go():
        ib, c = make()
        ib.multi_values = _multi(f"{DAY}:10000.0000000;{DAY2}:9000.0000000")
        await connected(c)
        p = c.spend_proof(c.now(), c._spend_read)
        assert (p.state, p.settled) == (PROVEN, D("9000")), p.reason
        assert c.session.permit is not None, c.session.entry_blocks
        await c.aclose()
    run(go())


def test_a_negative_later_date_latches_spend_negative():
    async def go():
        ib, c = make()
        ib.multi_values = _multi(f"{DAY}:10000.0000000;{DAY2}:-5.0000000")
        await connected(c)
        assert c.session.permit is None and "spend_negative" in c.session.entry_blocks
        assert len(c.orders.spend_negative_open()) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("bad", [f"{DAY}:10000.0000000;", f"{DAY}:10000.0000000,{DAY2}:9000.0000000",
                                 f"{DAY}:-5.0000000;{DAY2}:x"])
def test_a_malformed_two_date_schedule_refuses_the_permit_and_never_latches(bad):
    async def go():
        ib, c = make()
        ib.multi_values = _multi(bad)
        await connected(c)
        assert c.spend_proof(c.now(), c._spend_read).state == REFUSED
        assert c.session.permit is None and c.orders.spend_negative_open() == []
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 3. openOrderEnd never comes

@real_sdk
def test_real_sdk_a_late_open_order_end_resolves_the_next_read_with_its_partial_rows():
    """The SDK fact behind gap 3: one constant "openOrders" key. A timed-out read leaves its
    future and results behind (rows then go there, not to openOrderEvent); a late End pops
    whatever request is current, so the NEXT read resolves with what it holds so far."""
    import ib_async
    from ib_async import Contract, Order, OrderState

    async def go():
        ib = ib_async.IB()
        w, emitted = ib.wrapper, []
        ib.openOrderEvent += emitted.append
        first = w.startReq("openOrders", container=[])
        w.openOrder(13, Contract(conId=1), _broker_row(Order), OrderState(status="PreSubmitted"))
        first.cancel()                                                    # the caller's timeout
        assert "openOrders" in w._futures and len(w._results["openOrders"]) == 1 and emitted == []
        w.openOrder(14, Contract(conId=1), _broker_row(Order, orderId=14, permId=900004), OrderState(status="Submitted"))
        assert emitted == []                                              # still swallowed by the dead read
        second = w.startReq("openOrders", container=[])
        w.openOrderEnd()                                                  # the late End of the first
        assert second.done() and second.result() == []                    # the next read: partial (empty)
        w.openOrder(13, Contract(conId=1), _broker_row(Order), OrderState(status="PreSubmitted"))
        assert len(emitted) == 1                                          # its rows now arrive as events
    run(go())


def test_mini_fake_drops_the_end_once_and_answers_the_next_read():
    ib = MiniIB()
    ib.add_foreign(symbol="SPYX", action="SELL", qty=1)
    ib.all_open_drop_ends, rows = 1, []
    orig = ib.wrapper.openOrder
    ib.wrapper.openOrder = lambda *a: (rows.append(a[0]), orig(*a))

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ib.reqAllOpenOrdersAsync(), 0.2)
        assert len(rows) == 1                                         # the rows came, the End did not
        assert len(await asyncio.wait_for(ib.reqAllOpenOrdersAsync(), 0.2)) == 1
    run(go())


def _no_echo(ib):
    ib.bracket_oca_group = ""            # isolate gap 3 from gap 1


def _reads(ib):
    return ib.order_requests.count("reqAllOpenOrders")


async def _new_transport(ib, c, ts0):
    """A forced close and reconnect (unless the client already made one): a new socket."""
    if c.session.transport_seq == ts0:
        from tests.test_ibkr_equity import a_minute_later
        a_minute_later(ib, c)                      # R13: the reconnect's beat is a newer minute
        ib.disconnect()
        await asyncio.sleep(0)
        assert await c.connect()
    assert c.session.transport_seq != ts0


def test_a_dropped_end_once_then_a_normal_read_recovers_without_a_freeze(tmp_path, monkeypatch, s2):
    """Gap 3 as it happened: one read times out (its rows arrived, its End never did). Risk and
    Security (30 Dec, 15:35 UTC): that socket is tainted; every later open-order read on it is
    refused with nothing requested. After a forced close, a new transport reconciles and the
    read recovers: the stop proven from that read alone, no durable freeze left."""
    from stock_agent.ibkr import write_interlock as wil

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        _no_echo(ib)
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        ts0 = c.session.transport_seq
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        n = _reads(ib)
        if c.session.transport_seq == ts0:
            with pytest.raises(BrokerError):
                await c._refresh_open()                  # the same socket: refused
            assert _reads(ib) == n, "an open-order read was requested on the tainted socket"
        await _new_transport(ib, c, ts0)
        rows = await c._refresh_open()
        stop = _leg(ib, "-sl")
        assert any(t is stop for t in rows)
        assert rows.wire is not None and len([r for r in rows.wire if r["order_id"] == stop.order.orderId]) == 1
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched, why
        assert "bracket_unprotected" not in c.session.entry_blocks
        fpath = wil.freeze_path(c.orders)
        assert fpath is None or "bracket_unprotected" not in wil.read_freezes(fpath)
        await c.aclose()
    run(go())


def test_a_dropped_end_during_an_entry_fails_closed_or_retries_only_on_a_new_connection(tmp_path, monkeypatch, s2):
    """Risk and Security (30 Dec, 15:35 UTC): the entry whose open-order read timed out fails
    closed, nothing sent; on the tainted socket a later entry is refused too; only after a new
    transport reconciles is the next entry admitted."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        _no_echo(ib)
        ts0 = c.session.transport_seq
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await _send(c)
        assert ib.placed == [], "an entry was sent after its open-order read timed out"
        if c.session.transport_seq == ts0:
            n = _reads(ib)
            with pytest.raises(BrokerError):
                await _send(c, ref="sa-b-2")
            assert ib.placed == [] and _reads(ib) == n, "the tainted socket admitted an entry or a read"
        await _new_transport(ib, c, ts0)
        await _send(c, ref="sa-b-3")
        assert len(ib.placed) == 2
        await c.aclose()
    run(go())


def test_a_late_end_never_makes_the_next_read_complete_or_flat(tmp_path, monkeypatch, s2):
    """Risk: late openOrderEnd after a timed-out read. On the tainted socket a refusal by
    exception is fine; no value that reads as complete, flat or PROTECTED (or CLOSED) is ever
    returned there."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        _no_echo(ib)
        await _send(c)
        _fill_parent(ib, c)
        ts0 = c.session.transport_seq
        ib.all_open_drop_ends, ib.all_open_late_end = 1, True
        with pytest.raises(BrokerError):
            await c._refresh_open()
        try:
            rows = await c._refresh_open()
        except BrokerError:
            rows = None
        if c.session.transport_seq == ts0:
            assert rows is None, "a read on the tainted socket returned rows"
            cut = c._open_orders_cut
            assert cut is None or cut[3] is False, "a read on the tainted socket proved the account flat"
            await asyncio.sleep(0)
            try:
                p = await c.bracket_protection("SPYX")
            except BrokerError:
                p = None
            assert p not in (Protection.PROTECTED, Protection.CLOSED), p
            try:
                got = await c.bracket_check("SPYX")
            except BrokerError:
                got = None
            assert got is None or got[0] not in (Protection.PROTECTED, Protection.CLOSED), got
        await c.aclose()
    run(go())
