"""Security review, 30 Dec 2026: the late openOrderEnd, on the real ib_async futures path.

The shared MiniIB answers reqAllOpenOrders through its own ``_keyed_futs``, so the client's
timeout clean-up (``ib.wrapper._futures`` / ``_results`` pop) never touches anything there.
Here MiniIB's wrapper is swapped (for these tests only) for one whose "openOrders" request
runs ib_async's own ``Wrapper.startReq`` / ``Wrapper._endReq`` on real ``_futures`` /
``_results`` dicts, and whose openOrder appends to ``_results["openOrders"]`` or emits
openOrderEvent exactly as ib_async 2.1.0 ``Wrapper.openOrder`` does. The Gateway's answer to
each request is a script of chunks (rows, End), so a late End can land before, between or
after rows. One "openOrders" key; callbacks carry no request id (measured SDK fact, see
test_ibkr_first_fill_fidelity). Chunk timing (same socket read vs a later one) is INFERRED:
both are tested where it matters.

Cases (lead, 15:22 UTC): 1. zero own working orders + a late End giving ([], []);
2. one cached stop + a late End mid-stream before a competing manual SELL row, and stale rows
of the timed-out call; 3. own rows complete, a foreign row omitted after a timeout;
4. shared OCA membership on raw peer rows only; plus (15:35 UTC) two concurrent readers on
the one key. Ruling 15:35 UTC: after a timeout every open-order read on that physical socket
is refused, nothing requested, until a forced close and a new transport reconciles.
Synthetic ids only.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import ib_types
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from stock_agent.ibkr.client import IbkrClient
from tests import ibkr_mini_fake as mf
from tests.test_ibkr_equity import _gateway_marker, run  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _fill_parent, _leg, _position, _s2_client, _send, s2  # noqa: F401 - fixture

real_sdk = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")
has_clear = pytest.mark.skipif(not hasattr(IbkrClient, "clear_bracket_freeze"),
                               reason="no reviewed bracket-freeze clear on this line (always refused)")

END = "END"
FREEZE = "a bracket was found unprotected (test)"
SHARED_OCA = "S00000009"            # synthetic, 9 characters as the broker's


# ------------------------------------------------------------------ the real-SDK open-orders path

def _real_wrapper():
    from ib_async.wrapper import Wrapper
    return Wrapper


class _SdkWrapper(mf._MiniWrapper):
    """MiniIB's wrapper with ib_async's own futures/results path for the "openOrders" key."""

    def __init__(self, ib):
        super().__init__(ib)
        self._futures: dict = {}
        self._results: dict = {}
        self._reqId2Contract: dict = {}

    def startReq(self, key, contract=None, container=None):
        if key == "openOrders":
            return _real_wrapper().startReq(self, key, contract, container)
        return super().startReq(key, contract, container)

    def _endReq(self, key, result=None, success=True):
        if key == "openOrders":
            return _real_wrapper()._endReq(self, key, result, success)
        return super()._endReq(key)

    def openOrder(self, orderId, contract, order, orderState):  # noqa: N803
        super().openOrder(orderId, contract, order, orderState)          # the six-field fold
        trade = next((t for t in self._ib._trades
                      if t.order.orderId == orderId and t.order.clientId == order.clientId and orderId > 0
                      or orderId <= 0 and order.permId and t.order.permId == order.permId), None)
        if trade is None:                                                 # ib_async: a new Trade, raw order
            trade = mf.Trade(contract, order, mf.OrderStatus(orderId, orderState.status))
            self._ib._trades.append(trade)
        results = self._results.get("openOrders")                         # ib_async 2.1.0 wrapper.openOrder
        if results is None:
            self._ib.openOrderEvent.emit(trade)
        else:
            results.append(trade)

    def openOrderEnd(self):
        self._endReq("openOrders")


async def _sdk_all_open(self):
    """ib_async IB.reqAllOpenOrdersAsync: startReq("openOrders"), then the request is sent;
    the Gateway's answer follows the next scripted plan (default: every listed row, End)."""
    if self._order_info("reqAllOpenOrders"):
        await asyncio.get_running_loop().create_future()
    fut = self.wrapper.startReq("openOrders")
    plans = self.__dict__.setdefault("open_plans", [])
    _deliver(self, plans.pop(0) if plans else [["ROWS", END]])
    return await fut


def _deliver(ib, plan):
    """Chunk 0 a loop turn later (one socket read); chunk k after 50 ms * k (a later read)."""
    loop = asyncio.get_running_loop()

    def chunk(items):
        for it in items:
            if it == END:
                ib.wrapper.openOrderEnd()
            elif callable(it):
                it()
            else:
                pick = it[1] if isinstance(it, tuple) else (lambda t: True)
                for t in [t for t in ib._listed() if pick(t)]:
                    raw = copy.copy(ib.wire_order(t))
                    ib.wrapper.openOrder(t.order.orderId, t.contract, raw,
                                         SimpleNamespace(status=ib.wire_status.get(t.order.orderId,
                                                                                   t.orderStatus.status)))
                    if ib.status_on_listing:
                        ib.status(t, t.orderStatus.status)
    for k, items in enumerate(plan):
        if k == 0:
            loop.call_soon(chunk, items)
        else:
            loop.call_later(0.05 * k, chunk, items)


@pytest.fixture
def sdk_open(monkeypatch):
    if not ib_types.REAL_IB_ASYNC:
        pytest.skip("needs the real ib_async SDK")
    monkeypatch.setattr(mf, "_MiniWrapper", _SdkWrapper)
    monkeypatch.setattr(mf.MiniIB, "reqAllOpenOrdersAsync", _sdk_all_open)


def _stop_only(t):
    return t.order.orderRef.endswith("-sl")


def _own(c):
    cid = int(c.settings.client_id)
    return lambda t: t.order.clientId == cid


def _not_own(c):
    cid = int(c.settings.client_id)
    return lambda t: t.order.clientId != cid


def _flat_proven(c):
    cut = c._open_orders_cut
    return cut is not None and cut[3] is True


async def _time_out(c, ib, plan=(("ROWS",),)):
    """One reqAllOpenOrders whose End never comes (its rows per ``plan``): fails closed."""
    ib.open_plans = [[list(x) for x in plan]]
    with pytest.raises(BrokerError):
        await c._refresh_open()
    await asyncio.sleep(0)


def _manual_sell(ib, symbol="SPYX"):
    return ib.add_foreign(symbol=symbol, action="SELL", qty=1, order_type="STP", aux=39.0)


def _freeze(c, monkeypatch):
    c.freeze_entries("bracket_unprotected", FREEZE)
    if hasattr(wil, "hold_all_writes"):           # the emergency stop left every write HELD, durably
        wil.hold_all_writes(wil.interlock_path(c.orders), by="test", reason="emergency stop (test)")
    else:
        monkeypatch.setattr(wil, "read_state", lambda path: (wil.HELD, "emergency stop (test)"))
    return hashlib.sha256(FREEZE.encode()).hexdigest()


def _clear(c, sha):
    return c.clear_bracket_freeze(by="operator", proof="independent readback (test)", freeze_sha256=sha,
                                  symbol="SPYX", qty=1, stop_price="40.0")


# ------------------------------------------------------------------ 0. the shim is the real SDK

@real_sdk
@pytest.mark.parametrize("late", ["before_rows", "mid_rows"])
def test_the_shim_resolves_a_late_end_exactly_as_the_real_ib_async_wrapper(late):
    """The same message sequence on a real ib_async.IB and on the shim: the same partial
    result for the next read and the same rows left to openOrderEvent."""
    import ib_async
    from ib_async import Contract, Order, OrderState

    def row(oid, perm, cid=17):
        return Order(orderId=oid, clientId=cid, permId=perm, action="SELL", totalQuantity=1, orderType="STP",
                     auxPrice=40.0, account="U0000001")

    async def drive(w, ev):
        got = []
        ev += got.append
        first = w.startReq("openOrders", container=[])
        w.openOrder(13, Contract(conId=1), row(13, 900003), OrderState(status="PreSubmitted"))
        first.cancel()                                                    # the caller's timeout
        w._futures.pop("openOrders", None)                                # 259f76c's clean-up
        w._results.pop("openOrders", None)
        second = w.startReq("openOrders", container=[])
        if late == "mid_rows":
            w.openOrder(13, Contract(conId=1), row(13, 900003), OrderState(status="PreSubmitted"))
        w.openOrderEnd()                                                  # the first read's End
        w.openOrder(0, Contract(conId=1), row(0, 900007, cid=0), OrderState(status="PreSubmitted"))
        w.openOrderEnd()                                                  # the second read's End
        return second.done(), len(second.result()), len(got)

    async def go():
        real = ib_async.IB()
        fake = mf.MiniIB()
        fake.wrapper = _SdkWrapper(fake)
        fake._trades.append(mf.Trade(Contract(conId=1), row(13, 900003), mf.OrderStatus(13, "PreSubmitted")))
        real.wrapper.trades[real.wrapper.orderKey(17, 13, 900003)] = mf.Trade(
            Contract(conId=1), row(13, 900003), mf.OrderStatus(13, "PreSubmitted"))
        want = await drive(real.wrapper, real.openOrderEvent)
        assert want == (True, 1 if late == "mid_rows" else 0, 1)
        assert await drive(fake.wrapper, fake.openOrderEvent) == want
    run(go())


def test_the_client_drops_the_real_sdk_future_of_a_timed_out_read(tmp_path, monkeypatch, s2, sdk_open):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        assert isinstance(ib.wrapper, _SdkWrapper)
        await _time_out(c, ib)
        assert "openOrders" not in ib.wrapper._futures and "openOrders" not in ib.wrapper._results
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 1. nothing own + a late End

@pytest.mark.parametrize("bump", ["none", "1100", "1100_1102"])
def test_after_a_timeout_a_late_end_empty_read_never_proves_flat_or_admits_a_buy_on_the_same_socket(
        tmp_path, monkeypatch, s2, sdk_open, bump):
    """Zero cached own working orders. The late End resolves the next read with ([], []):
    until a NEW physical connection (session.transport_seq) reconciles, no flat proof and no
    BUY. A 1100 / 1100+1102 generation bump on the same socket must not lift it."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ts0 = c.session.transport_seq
        await _time_out(c, ib)
        reads = ib.order_requests.count("reqAllOpenOrders")
        if bump != "none":
            ib.errorEvent.emit(-1, 1100, "connectivity lost", None)
        if bump == "1100_1102":
            ib.errorEvent.emit(-1, 1102, "connectivity restored, data maintained", None)
        ib.open_plans = [[[END], ["ROWS", END]]]          # the dead read's End, then this read's own
        try:
            await c._refresh_open()
        except BrokerError:
            pass
        assert not (_flat_proven(c) and c.session.transport_seq == ts0), \
            "a read on the timed-out socket proved the account flat"
        n = len(ib.placed)
        try:
            await _send(c)
        except BrokerError:
            pass
        assert len(ib.placed) == n or c.session.transport_seq != ts0, \
            "a BUY was admitted on the socket of the timed-out open-order read"
        assert c.session.transport_seq != ts0 or ib.order_requests.count("reqAllOpenOrders") == reads, \
            "an open-order read was requested on the tainted socket (Risk/Security, 30 Dec 15:35 UTC)"
        await c.aclose()
    run(go())


def test_after_the_late_end_a_new_physical_connection_reconciles_and_proves_flat(tmp_path, monkeypatch, s2,
                                                                                 sdk_open):
    """The other side of case 1 (liveness): a new socket, a complete read, flat proven."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ts0 = c.session.transport_seq
        await _time_out(c, ib)
        ib.disconnect()
        assert await c.connect()
        assert c.session.transport_seq != ts0
        await c._refresh_open()
        assert _flat_proven(c)
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 2. one cached stop + a manual SELL

async def _protected_with_manual_sell(tmp_path, monkeypatch, *, echo=False):
    """echo=False: no broker OCA echo (OCA is not what these tests are about; the reviewed
    freeze clear needs the pinned echo, so its tests pass echo=True)."""
    ib, c = await _s2_client(tmp_path, monkeypatch)
    if not echo:
        ib.bracket_oca_group = ""
    await _send(c)
    _fill_parent(ib, c)
    assert await c.bracket_protection("SPYX") == Protection.PROTECTED
    return ib, c


def test_control_a_complete_read_with_the_manual_sell_is_not_protected(tmp_path, monkeypatch, s2, sdk_open):
    async def go():
        ib, c = await _protected_with_manual_sell(tmp_path, monkeypatch)
        _manual_sell(ib)
        p, why, _l = await c.bracket_check("SPYX")
        assert p != Protection.PROTECTED, why
        await c.aclose()
    run(go())


@has_clear
def test_control_the_freeze_clear_succeeds_on_a_clean_connection(tmp_path, monkeypatch, s2, sdk_open):
    async def go():
        ib, c = await _protected_with_manual_sell(tmp_path, monkeypatch, echo=True)
        got = await _clear(c, _freeze(c, monkeypatch))
        assert got["cleared"] == ["bracket_unprotected"]
        await c.aclose()
    run(go())


def _case2_plans(c, how):
    """The next read after the timeout: ``mid_split`` = row 1 (the stop), the dead read's End,
    then the manual SELL and this read's End on a later socket read; ``mid_burst`` = the same
    in one socket read; ``stale`` = the dead read's own (stop-only) rows and its End first."""
    if how == "mid_split":
        return [[("ROWS", _stop_only), END], [("ROWS", lambda t: not _stop_only(t)), END]]
    if how == "mid_burst":
        return [[("ROWS", _stop_only), END, ("ROWS", lambda t: not _stop_only(t)), END]]
    return [[("ROWS", _stop_only), END], ["ROWS", END]]


@pytest.mark.parametrize("how", ["mid_split", "mid_burst", "stale"])
def test_a_late_end_before_a_competing_manual_sell_row_never_reads_protected(tmp_path, monkeypatch, s2, sdk_open,
                                                                            how):
    async def go():
        ib, c = await _protected_with_manual_sell(tmp_path, monkeypatch)
        if how == "stale":                         # the dead read's rows never came before its timeout
            await _time_out(c, ib, plan=((),))
            _manual_sell(ib)                       # placed meanwhile: its rows are this read's, later
        else:
            _manual_sell(ib)
            await _time_out(c, ib)
        ib.open_plans = [_case2_plans(c, how)]
        try:
            p, why, _l = await c.bracket_check("SPYX")
        except BrokerError as e:
            p, why = None, str(e)
        assert p != Protection.PROTECTED, f"PROTECTED with a working manual SELL unseen ({how}): {why}"
        await c.aclose()
    run(go())


@has_clear
@pytest.mark.parametrize("how", ["mid_split", "mid_burst", "stale"])
def test_a_late_end_before_a_competing_manual_sell_row_never_permits_the_freeze_clear(tmp_path, monkeypatch, s2,
                                                                                      sdk_open, how):
    async def go():
        ib, c = await _protected_with_manual_sell(tmp_path, monkeypatch, echo=True)
        sha = _freeze(c, monkeypatch)
        if how == "stale":
            await _time_out(c, ib, plan=((),))
            _manual_sell(ib)
        else:
            _manual_sell(ib)
            await _time_out(c, ib)
        ib.open_plans = [_case2_plans(c, how)]
        with pytest.raises(BrokerError):           # refused, or the read itself failed closed
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 3. own rows complete, a foreign row omitted

def _log_places(ib, c):
    """The transport each placeOrder went out on (the order-write boundary)."""
    on, orig = [], ib.placeOrder

    def place(contract, order):
        on.append(c.session.transport_seq)
        return orig(contract, order)
    ib.placeOrder = place
    return on


def _advance(ib, c, seconds):
    """Wall and monotonic together (R13/R14): a reconnect's beat is a newer minute."""
    from datetime import timedelta
    ib.now += timedelta(seconds=seconds)
    c.skip += seconds


async def _new_socket(ib, c, ts0):
    """After the product's forced close (b3ed837: once per taint, bounded) or, on a line
    without it, a test close: a NEW transport that connects and reconciles."""
    await asyncio.sleep(0.05)                      # the close waits for the write lock
    if c.session.transport_seq == ts0:
        _advance(ib, c, 60)
        if ib.isConnected():
            ib.disconnect()
            await asyncio.sleep(0)
        assert await c.connect()
    assert c.session.transport_seq != ts0


@pytest.mark.parametrize("gone", [False, True], ids=["still_working", "gone_by_the_next_read"])
@pytest.mark.parametrize("action", ["admission", "repair", "modify"])
def test_after_a_timeout_a_read_missing_a_foreign_row_allows_no_admission_repair_or_modify(
        tmp_path, monkeypatch, s2, sdk_open, action, gone):
    """Every own row listed, the manual SELL's row after the late End (a later socket read).
    Nothing is admitted, repaired or modified on the tainted socket (whenever the product
    closes it). After the close only a new transport that reconciles restores proof, and its
    read shows the manual SELL while it still exists. ``gone``: the manual SELL is no longer
    working at the next read (never seen on the tainted socket)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""          # no broker OCA echo: d75715f refuses modify/resize with one
        monkeypatch.setattr(c, "_bracket_admission", lambda *a: None)
        await _send(c, qty=10 if action == "repair" else 1)
        stop = _leg(ib, "-sl")
        if action == "repair":                     # a partial parent fill: the E5 incident resizes the stop
            ib.fill(_leg(ib, ""), 4, 50.0, "0001.b1")
            _position(ib, 4)
        else:
            _fill_parent(ib, c)
            assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        ts0 = c.session.transport_seq
        placed_on = _log_places(ib, c)
        manual = _manual_sell(ib)
        await _time_out(c, ib)
        ib.open_plans = [[[("ROWS", _own(c)), END], [("ROWS", _not_own(c)), END]]]
        if gone:
            try:
                await c._refresh_open()            # the cut read: own rows only, then the SELL's row late
            except BrokerError:
                pass                               # refused on the tainted socket: fine
            await asyncio.sleep(0.1)
            manual.orderStatus.status = "Cancelled"
        try:
            await _act(c, action)
        except BrokerError:
            pass
        assert ts0 not in placed_on, f"{action} went ahead on the socket of the timed-out open-order read"
        # the new transport restores proof only through its own complete read
        await _new_socket(ib, c, ts0)
        rows = await c._refresh_open()
        assert any(t is manual for t in rows) is (not gone), "the new socket's read does not show the inventory"
        if action != "repair":
            p = await c.bracket_protection("SPYX")
            assert (p == Protection.PROTECTED) is gone, p
        await c.aclose()
    run(go())


async def _act(c, action):
    if action == "admission":
        await _send(c, ref="sa-b-2", symbol="QQQX")
    elif action == "repair":
        await c.bracket_check("SPYX")
    else:
        await c.bracket_modify("SPYX", leg="stop", price=44.55, last_price=45.0)


def test_control_with_the_manual_sell_seen_the_repair_resizes_or_refuses(tmp_path, monkeypatch, s2, sdk_open):
    """No timeout: records what the E5 repair does with a working manual SELL fully seen
    (the case 3 repair test is about the timed-out socket, whatever this does)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""
        monkeypatch.setattr(c, "_bracket_admission", lambda *a: None)
        await _send(c, qty=10)
        ib.fill(_leg(ib, ""), 4, 50.0, "0001.b1")
        _position(ib, 4)
        _manual_sell(ib)
        _p, why, latched = await c.bracket_check("SPYX")
        assert latched, why
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 3b. two readers on one key

def test_two_concurrent_open_order_reads_are_serialised_or_fail_closed(tmp_path, monkeypatch, s2, sdk_open):
    """ib_async keeps ONE "openOrders" future and results list: a second reqAllOpenOrders
    sent while the first is answering takes over both, so the first read's End ends the
    second read with only the rows after its start (here: none, the stop's row went to the
    first) and the first caller is starved. Each caller must get the whole inventory (the
    product serialises the reads) or a BrokerError (fails closed); never a list without the
    working stop."""
    async def go():
        ib, c = await _protected_with_manual_sell(tmp_path, monkeypatch)
        stop = _leg(ib, "-sl")
        ib.open_plans = [[[("ROWS", _stop_only)], [("ROWS", lambda t: not _stop_only(t)), END]]]

        async def second():
            await asyncio.sleep(0.01)                  # after the first read's stop row, before its End
            return await c._refresh_open()
        got = await asyncio.gather(c._refresh_open(), second(), return_exceptions=True)
        for g in got:
            if isinstance(g, BaseException):
                assert isinstance(g, BrokerError), repr(g)
            else:
                assert any(t is stop for t in g), "a concurrent open-order read returned without the working stop"
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 3c. the bounded forced close (b3ed837)

needs_close = pytest.mark.skipif(not hasattr(IbkrClient, "_taint_close"),
                                 reason="no forced close of a tainted socket on this line")


def _alerts(c):
    got = []
    c.session.alert = lambda *a: got.append(a)
    return got


async def _timeout_and_close(ib, c):
    """One open-order timeout; True when the product then closed the socket itself."""
    seq = c.session.transport_seq
    await _time_out(c, ib)
    await asyncio.sleep(0.05)                      # the close waits for the write lock
    return not ib.isConnected() or c.session.transport_seq != seq      # (the supervisor may be quicker)


async def _reconnect(ib, c):
    if not ib.isConnected():
        assert await c.connect()
    await c._refresh_open()                        # the new socket's read counts (the taint ended)


@needs_close
def test_a_second_timeout_within_300_s_of_a_forced_close_does_not_close_again_and_holds_entries(
        tmp_path, monkeypatch, s2, sdk_open):
    """Risk 30 Dec: forced closes at least 300 s apart. A second timeout 60 s after the
    first close: no second close (the same socket stays), entries blocked, the operator
    paged, every open-order read on it refused."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        alerts = _alerts(c)
        assert await _timeout_and_close(ib, c), "the first timeout did not close the tainted socket"
        _advance(ib, c, 60)
        await _reconnect(ib, c)
        ts1 = c.session.transport_seq
        assert not await _timeout_and_close(ib, c), "a second forced close inside 300 s"
        assert c.session.transport_seq == ts1
        assert "open_orders_close_spacing" in c.session.entry_blocks
        assert any(a[3] == "ibkr:open_orders_close_spacing" and a[0] == "critical" for a in alerts), alerts
        n = len(ib.placed)
        with pytest.raises(BrokerError):
            await _send(c)
        assert len(ib.placed) == n
        with pytest.raises(BrokerError):
            await c._refresh_open()
        await c.aclose()
    run(go())


@needs_close
def test_past_three_forced_closes_the_tainted_socket_is_held_and_paged_and_never_ready(
        tmp_path, monkeypatch, s2, sdk_open):
    """At most 3 forced closes per process (each over 300 s apart here). The fourth
    timeout: no close, entries held, the operator paged; "no ready" taken as: the account
    unproven and every open-order read on the socket refused (INFERRED reading)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        alerts = _alerts(c)
        for i in range(3):
            assert await _timeout_and_close(ib, c), f"forced close {i + 1} did not happen"
            _advance(ib, c, 301)
            await _reconnect(ib, c)
        ts = c.session.transport_seq
        assert not await _timeout_and_close(ib, c), "a fourth forced close"
        assert c.session.transport_seq == ts and ib.isConnected()
        assert "open_orders_close_limit" in c.session.entry_blocks
        assert any(a[3] == "ibkr:open_orders_close_limit" and a[0] == "critical" for a in alerts), alerts
        assert "account_proof" in c.session.entry_blocks
        n = len(ib.placed)
        with pytest.raises(BrokerError):
            await _send(c)
        assert len(ib.placed) == n
        with pytest.raises(BrokerError):
            await c._refresh_open()
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 4. shared OCA on raw peer rows only

@pytest.mark.parametrize("shared", [False, True])
def test_a_shared_oca_seen_only_on_a_raw_peer_row_is_unknown(tmp_path, monkeypatch, s2, sdk_open, shared):
    """The stop's broker OCA echo, and a working order of another client the SDK already
    holds (its cached ocaGroup stays "": ib_async never folds ocaGroup onto a known Trade)
    whose RAW row carries the same OCA group. shared=False is the control (PROTECTED)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = SHARED_OCA
        await _send(c)
        _fill_parent(ib, c)
        peer = ib.add_foreign(symbol="QQQX", action="BUY", qty=1, order_type="LMT", aux=0.0, client_id=5,
                              order_id=41)
        peer.contract.conId = 1341                                       # another contract, attributed
        if shared:
            w = ib.wire_order(peer)
            w.ocaGroup, w.ocaType = SHARED_OCA, 3
        assert getattr(peer.order, "ocaGroup", "") == ""                 # not on the cached order
        p = await c.bracket_protection("SPYX")
        if shared:
            assert p == Protection.UNKNOWN, f"a shared OCA on a raw peer row read {p}"
        else:
            assert p == Protection.PROTECTED, p
        await c.aclose()
    run(go())
