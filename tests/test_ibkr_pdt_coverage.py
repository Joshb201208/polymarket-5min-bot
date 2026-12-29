"""The durable PDT execution-coverage stamp (lead PDT ruling P1, 29 Dec 2026). Synthetic only."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import orders_store
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.ports import MemoryOrderStore
from tests.ibkr_mini_fake import Position
from tests.test_ibkr_equity import LIVE, _gateway_marker, stock  # noqa: F401 - autouse fixture (the health marker)

S = date(2031, 3, 4)
AT = datetime(2031, 3, 4, 21, 5, tzinfo=timezone.utc)        # 16:05 New York


@pytest.mark.parametrize("kind", ["sqlite", "memory"])
def test_stamps_are_append_only_per_session_and_validated(tmp_path, kind):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3") if kind == "sqlite" else MemoryOrderStore()
    try:
        assert s.exec_coverage(S) == []
        s.stamp_exec_coverage(S, at=AT, after_close=True, working=1, exposure=0, send_seq=s.send_high_water())
        s.stamp_exec_coverage(S, at=AT, after_close=False, working=0, exposure=0, send_seq=s.send_high_water())
        s.stamp_exec_coverage(date(2031, 3, 5), at=AT, after_close=True, working=0, exposure=0, send_seq=s.send_high_water())
        assert s.exec_coverage(S) == [(AT.isoformat(), True, 1, 0, 0), (AT.isoformat(), False, 0, 0, 0)]
        for bad in (dict(at=AT.replace(tzinfo=None), working=0, exposure=0), dict(at=AT, working=-1, exposure=0),
                    dict(at=AT, working=0, exposure=True), dict(at=AT, working=0.0, exposure=0)):
            with pytest.raises(ValueError):
                s.stamp_exec_coverage(S, after_close=True, send_seq=0, **bad)
        with pytest.raises(ValueError):
            s.stamp_exec_coverage(S, at=AT, after_close=True, working=0, exposure=0, send_seq=-1)
        assert len(s.exec_coverage(S)) == 2
    finally:
        if kind == "sqlite":
            s._db.close()


def test_a_sqlite_stamp_is_durable_and_records_the_send_high_water(tmp_path):
    path = tmp_path / "orders.sqlite3"
    s = SqliteOrderStore(path)
    s.record_send("sa-cov-1", client_id=7, submitted_at=AT)
    s.stamp_exec_coverage(S, at=AT, after_close=True, working=0, exposure=0, send_seq=s.send_high_water())
    s.record_send("sa-cov-2", client_id=7, submitted_at=AT)
    s._db.close()
    again = SqliteOrderStore(path)
    try:
        (_at, _close, _w, _x, seq), = again.exec_coverage(S)
        assert seq >= 1
        assert orders_store.sends_after(again._db, seq) == [AT.isoformat()]     # only the later send
        assert orders_store.sends_after(again._db, seq - 1)[-1] == AT.isoformat()
    finally:
        again._db.close()


@pytest.mark.parametrize("kind", ["sqlite", "memory"])
def test_a_send_logged_after_the_pinned_high_water_refuses_the_stamp(tmp_path, kind):
    """Risk U2: the high-water pinned before the reads; a send since then = no stamp."""
    s = SqliteOrderStore(tmp_path / "orders.sqlite3") if kind == "sqlite" else MemoryOrderStore()
    try:
        pinned = s.send_high_water()
        s.record_send("sa-cov-3", client_id=7, submitted_at=AT)
        assert s.send_high_water() > pinned
        assert s.stamp_exec_coverage(S, at=AT, after_close=True, working=0, exposure=0, send_seq=pinned) == 0
        assert s.exec_coverage(S) == []
        assert s.stamp_exec_coverage(S, at=AT, after_close=True, working=0, exposure=0,
                                     send_seq=s.send_high_water()) > 0
    finally:
        if kind == "sqlite":
            s._db.close()


def test_no_code_path_updates_or_deletes_a_stamp():
    import inspect
    import re

    src = inspect.getsource(orders_store)
    assert not re.search(r"(UPDATE|DELETE FROM)\s+exec_coverage", src)


# ------------------------------------------------------------------ client.reconcile_session_close


def _recon(*, allow=True, at=None, patch=None, own_buy=False, working_buy=False, stop=None, then=None,
           prove=True):
    from datetime import timedelta

    from tests.test_ibkr_equity import connected, make, req, run

    async def go():
        ib, c = make(allow=allow)
        await connected(c)
        if own_buy:
            await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-cov-b"))
            ib.fill(ib._trades[-1], 1, 50.0, "0000c.01")
        if working_buy:
            await c.submit_order(req(qty=2, limit_price=40.0, client_order_id="sa-cov-w"))
        c.fills.persistent = True
        ib.now = at or ib.now + timedelta(hours=6, minutes=5)         # 16:05 New York by default
        if prove:
            await c._check_clock_proven()        # the bot's normal refresh proves the clock (review J2)
        if patch is not None:
            patch(ib, c)
        placed = len(ib.placed)
        got = await c.reconcile_session_close(stop=stop)
        if then is not None:
            then(ib, c)
        rows = c.orders.exec_coverage(date(2026, 11, 24))
        sent = len(ib.placed) - placed
        await c.aclose()
        return got, rows, sent
    return run(go())


def test_a_post_close_reconciliation_stamps_the_session_and_sends_nothing():
    got, rows, sent = _recon()
    assert got == "after_close" and sent == 0
    (at, after_close, working, exposure, _seq), = rows
    assert (after_close, working, exposure) == (True, 0, 0)
    assert datetime.fromisoformat(at) >= datetime(2026, 11, 24, 21, 0, tzinfo=timezone.utc)


def test_a_reconciliation_before_the_close_is_stamped_as_not_after_close():
    got, rows, _ = _recon(at=datetime(2026, 11, 24, 20, 0, tzinfo=timezone.utc))      # 15:00 New York
    assert got == "pre_close" and rows[0][1] is False


def test_an_own_buy_filled_today_with_no_sell_is_open_exposure_at_the_stamp():
    got, rows, _ = _recon(own_buy=True)
    assert got == "after_close" and rows[0][3] == 1


def test_paper_never_stamps():
    got, rows, sent = _recon(allow=False)
    assert (got, rows, sent) == ("none", [], 0)


def _unproven(ib, c):
    c._clock_epoch += 1                          # a clock fault since: the existing proof no longer holds


def _foreign(ib, c):
    c._ours = lambda *a: False


def _rolls(ib, c):
    from datetime import timedelta

    real = c._positions

    async def later(*a, **kw):
        out = await real(*a, **kw)
        ib.now += timedelta(hours=8)                                 # 00:05 New York, the next date
        return out
    c._positions = later


def _not_durable(ib, c):
    c.fills.persistent = False


@pytest.mark.parametrize("patch", [_unproven, _foreign, _rolls, _not_durable])
def test_no_stamp_without_a_proven_clock_own_executions_the_same_date_or_a_durable_journal(patch):
    got, rows, sent = _recon(own_buy=patch is _foreign, patch=patch)
    assert (got, rows, sent) == ("none", [], 0)


def test_a_failed_read_raises_and_stamps_nothing():
    def broken(ib, c):
        async def fail():
            raise BrokerError("timeout", "no answer", path="ibkr:reqAllOpenOrders")
        c._refresh_open = fail
    with pytest.raises(BrokerError):
        _recon(patch=broken)


def test_a_read_that_straddles_the_close_is_not_an_after_close_stamp():
    """Risk U1: the clock is proven at or after the close BEFORE the execution request; a
    read started before the close is not after-close even when it ends after it."""
    from datetime import timedelta

    def straddle(ib, c):
        real = c._journal_executions

        async def slow(**kw):
            out = await real(**kw)
            ib.now += timedelta(seconds=2)                           # the close passes mid-read
            mono = c.session._mono                                   # wall and monotonic together
            c.session._mono = lambda: mono() + 2.0
            return out
        c._journal_executions = slow
    got, rows, _ = _recon(at=datetime(2026, 11, 24, 20, 59, 59, tzinfo=timezone.utc), patch=straddle)
    assert got == "pre_close" and rows[0][1] is False
    assert datetime.fromisoformat(rows[0][0]) >= datetime(2026, 11, 24, 21, 0, tzinfo=timezone.utc)


def _send_between(ib, c):
    real = c._refresh_open

    async def then_send():
        out = await real()
        c.orders.record_send("sa-cov-x", client_id=7, submitted_at=ib.now)
        return out
    c._refresh_open = then_send


def _fill_between(ib, c):
    real = c._positions

    async def then_fill(*a, **kw):
        out = await real(*a, **kw)
        ib.fill(ib._trades[-1], 1, 40.0, "0000c.02")
        return out
    c._positions = then_fill


@pytest.mark.parametrize("patch", [_send_between, _fill_between])
def test_a_send_or_a_fill_between_the_reads_writes_no_stamp(patch):
    """Risk U2: the send high-water and the event mark are pinned before the reads."""
    got, rows, sent = _recon(working_buy=True, patch=patch)
    assert (got, rows, sent) == ("none", [], 0)


def test_the_cut_with_a_working_buy_counts_it_and_reads_completed_and_positions():
    got, rows, _ = _recon(working_buy=True)
    assert got == "after_close" and rows[0][2:4] == (1, 1)


def _acct(value):
    def patch(ib, c):
        ib.fill(ib._trades[-1], 1, 40.0, "0000c.03")
        ib.executions[-1].execution.acctNumber = value
    return patch


@pytest.mark.parametrize("value", ["", "U0000002"])
def test_an_execution_without_this_account_is_not_pinned_evidence(value):
    """Risk U3: an empty or another acctNumber refuses the stamp."""
    got, rows, _ = _recon(working_buy=True, patch=_acct(value))
    assert (got, rows) == ("none", [])


def test_a_position_bought_today_is_exposure_even_when_the_journal_pairs_it():
    """Exposure comes from this cut's positions too: a held symbol with a BUY fill today."""
    def held(ib, c):
        ib.fill(ib._trades[-1], 2, 40.0, "0000c.04")
        sym = ib._trades[-1].contract.symbol
        c.fills.record_execution(ib._trades[-1].contract, type(ib.executions[-1].execution)(
            execId="0000d.01", acctNumber=c.account, side="SLD", shares=2, price=41.0, permId=ib._trades[-1].order.permId,
            clientId=ib._trades[-1].order.clientId, orderId=ib._trades[-1].order.orderId, cumQty=2,
            orderRef=ib._trades[-1].order.orderRef))
        ib.positions = [Position(LIVE, stock(sym), 2, 40.0)]     # still held by this read
    got, rows, _ = _recon(working_buy=True, patch=held)
    assert got == "after_close" and rows[0][3] == 1


def test_a_stamp_does_not_make_a_fresh_epoch_look_used_but_a_short_latch_does(tmp_path):
    """State ledger L1: an exec_coverage row (read-only reconciliation) never holds the
    start of a never-admitted epoch; a short_position latch still does."""
    from stock_agent.ibkr import write_interlock as wil
    from tests.test_ibkr_bootstrap_interlock import DB, _epoch, _rec

    data = _epoch(tmp_path)
    rec = _rec(data / (DB + ".write-interlock"))
    assert wil.never_admitted(data / DB, rec) == []
    s = SqliteOrderStore(data / DB)
    assert s.stamp_exec_coverage(S, at=AT, after_close=True, working=0, exposure=0, send_seq=s.send_high_water())
    s.close()
    assert wil.never_admitted(data / DB, rec) == []
    import sqlite3
    con = sqlite3.connect(data / DB)
    con.execute("DELETE FROM exec_coverage")
    con.commit()
    con.close()
    assert wil.never_admitted(data / DB, rec) == ["exec_coverage had rows deleted"]
    (tmp_path / "b").mkdir()
    data = _epoch(tmp_path / "b")
    rec = _rec(data / (DB + ".write-interlock"))
    s = SqliteOrderStore(data / DB)
    s.latch_short_position("con:1", "synthetic", at=AT)
    s.close()
    assert wil.never_admitted(data / DB, rec) == ["short_position has 1 rows"]


def test_v1_an_own_fill_without_its_permid_blocks_the_stamp_until_a_correction_carries_it():
    """Risk V1: activities() hides the permId-0 own row; the unfiltered scan does not."""
    def perm0(ib, c):
        t = ib._trades[-1]
        perm, t.order.permId = t.order.permId, 0
        ib.fill(t, 2, 40.0, "0000e.01")
        t.order.permId = perm
        ib.executions.clear()                                    # the gateway re-serves nothing today
    got, rows, _ = _recon(working_buy=True, patch=perm0)
    assert (got, rows) == ("none", [])

    def corrected(ib, c):
        perm0(ib, c)
        t = ib._trades[-1]
        c.fills.record_execution(t.contract, type(ib._trades[-1].fills[-1].execution)(
            execId="0000e.02", acctNumber=c.account, side="BOT", shares=2, price=40.0, permId=t.order.permId,
            clientId=t.order.clientId, orderId=t.order.orderId, cumQty=2, orderRef=t.order.orderRef))
    got, rows, _ = _recon(working_buy=True, patch=corrected)
    assert got == "after_close" and len(rows) == 1


# ------------------------------------------------------------------ scheduler hook review H1/H4/H5 (30 Dec 2026)


def _count_clock(seen):
    def patch(ib, c):
        real = c._check_clock_proven

        async def counted():
            seen.append("check")
            return await real()
        c._check_clock_proven = counted
    return patch


def test_j2_the_existing_fresh_proof_is_reused_and_no_clock_request_is_ever_issued():
    seen = []
    got, rows, sent = _recon(patch=_count_clock(seen))
    assert seen == [] and got == "after_close" and len(rows) == 1 and sent == 0


@pytest.mark.parametrize("why", ["stale", "wall_step_since"])
def test_j2_no_fresh_proof_returns_none_without_a_clock_request(why):
    from stock_agent.ibkr.client import CLOCK_WINDOW_S

    seen = []

    def stale(ib, c):
        _count_clock(seen)(ib, c)
        at, mono = c._clock_last_judged
        c._clock_last_judged = (at, mono - CLOCK_WINDOW_S - 1)
    got, rows, sent = _recon(patch=stale if why == "stale" else _count_clock(seen), prove=why == "stale")
    assert (got, rows, sent, seen) == ("none", [], 0, [])


def _requests(c, log):
    for name in ("_journal_executions", "_refresh_open", "_load_completed", "_positions"):
        real = getattr(c, name)

        def wrap(real=real, name=name):
            async def counted(*a, **kw):
                log.append(name)
                return await real(*a, **kw)
            return counted
        setattr(c, name, wrap())


@pytest.mark.parametrize("pending_before", [1, 2, 3, 4])
def test_j3_protective_work_pending_before_any_request_abandons_with_no_stamp(pending_before):
    log = []

    def stop():
        return len(log) >= pending_before - 1         # protective work appears before request N
    got, rows, sent = _recon(patch=lambda ib, c: _requests(c, log), stop=stop)
    assert (got, rows, sent) == ("none", [], 0)
    assert len(log) == pending_before - 1            # no request started once it was pending


_WIRE = ("reqExecutionsAsync", "reqAllOpenOrdersAsync", "reqCompletedOrdersAsync", "reqPositionsAsync",
         "reqCurrentTimeAsync", "connectAsync")


def _wire(ib, log):
    """Count what actually reaches the (fake) wire: requests dispatched and connects."""
    for name in _WIRE:
        real = getattr(ib, name)

        def wrap(real=real, name=name):
            def sent(*a, **kw):
                log.append(name)
                return real(*a, **kw)
            return sent
        setattr(ib, name, wrap())


@pytest.mark.parametrize("why", ["not_started", "resync_pending", "resync_running", "disconnected"])
def test_k1_only_an_already_ready_session_runs_it_never_a_connect_resync_or_clock_request(why):
    import asyncio
    from datetime import timedelta

    from tests.test_ibkr_equity import connected, make, run

    async def go():
        ib, c = make()
        c.fills.persistent = True
        log = []
        if why != "not_started":
            await connected(c)
            ib.now = ib.now + timedelta(hours=6, minutes=5)
            await c._check_clock_proven()             # a fresh proof exists: readiness alone decides
        held = None
        if why == "resync_pending":
            c.session.reconciled_generation = -1      # this generation is not reconciled yet
        elif why == "resync_running":
            held = c.session._resync_lock
            await held.acquire()
        elif why == "disconnected":
            ib.isConnected = lambda: False
        _wire(ib, log)
        got = await c.reconcile_session_close()
        if held is not None:
            held.release()
        rows = c.orders.exec_coverage(date(2026, 11, 24))
        await asyncio.sleep(0)
        if why != "disconnected":
            await c.aclose()
        return got, rows, log
    got, rows, log = run(go())
    assert (got, rows, log) == ("none", [], [])


@pytest.mark.parametrize("where", ["open_lock", "completed_lock", "positions_lock", "pacing"])
def test_k2_priority_pending_while_queued_abandons_at_dispatch_and_other_callers_still_dispatch(where):
    import asyncio
    from datetime import timedelta

    from tests.test_ibkr_equity import connected, make, run

    req_of = {"open_lock": "reqAllOpenOrdersAsync", "completed_lock": "reqCompletedOrdersAsync",
              "positions_lock": "reqPositionsAsync", "pacing": "reqExecutionsAsync"}

    async def go():
        ib, c = make()
        await connected(c)
        c.fills.persistent = True
        ib.now = ib.now + timedelta(hours=6, minutes=5)
        await c._check_clock_proven()
        log = []
        _wire(ib, log)
        pending = False
        gate = asyncio.Event()
        if where == "pacing":
            real_throttle = c.session.throttle
            calls = []

            async def throttle():
                calls.append(1)
                if len(calls) == 1:
                    await gate.wait()                 # the reconcile's first request waits on pacing
                return await real_throttle()
            c.session.throttle = throttle
            task = asyncio.ensure_future(c.reconcile_session_close(stop=lambda: pending))
            while not calls:
                await asyncio.sleep(0)
        else:
            lock = getattr(c, f"_{where}")
            await lock.acquire()                      # protective work holds the key lock
            task = asyncio.ensure_future(c.reconcile_session_close(stop=lambda: pending))
            for _ in range(200):
                await asyncio.sleep(0)
                if lock._waiters:
                    break
            assert lock._waiters, "the reconcile is queued on the lock"
        pending = True                                # protection/shutdown became pending meanwhile
        other = None
        if where == "open_lock":                      # another caller queued behind it: no gate
            other = asyncio.ensure_future(c._refresh_open())
            await asyncio.sleep(0)
        if where == "pacing":
            gate.set()
        else:
            lock.release()
        got = await task
        if other is not None:
            await other
        rows = c.orders.exec_coverage(date(2026, 11, 24))
        await c.aclose()
        return got, rows, log
    got, rows, log = run(go())
    assert got == "none" and rows == []
    if where == "open_lock":
        assert log == ["reqExecutionsAsync", "reqAllOpenOrdersAsync"]   # only the other caller's read
    elif where == "pacing":
        assert log == []
    else:
        assert req_of[where] not in log


def test_m1_a_child_task_spawned_during_the_reconcile_is_not_gated_the_owner_is():
    import asyncio
    from datetime import timedelta

    from tests.test_ibkr_equity import connected, make, run

    async def go():
        ib, c = make()
        await connected(c)
        c.fills.persistent = True
        ib.now = ib.now + timedelta(hours=6, minutes=5)
        await c._check_clock_proven()
        log = []
        _wire(ib, log)
        pending = False
        child = []
        real_completed = c._load_completed

        async def completed_then_spawn():
            nonlocal pending
            pending = True                                # stop is True from here on
            child.append(asyncio.ensure_future(c._positions()))   # inherits the context copy
            await child[0]                                # the child's read goes out
            return await real_completed()                # the owner's completed read: gated
        c._load_completed = completed_then_spawn
        got = await c.reconcile_session_close(stop=lambda: pending)
        rows = c.orders.exec_coverage(date(2026, 11, 24))
        await c.aclose()
        return got, rows, log
    got, rows, log = run(go())
    assert (got, rows) == ("none", [])
    assert log == ["reqExecutionsAsync", "reqAllOpenOrdersAsync", "reqPositionsAsync"]   # no completed read


def test_k2_no_gate_outside_the_reconcile_other_callers_unchanged():
    from stock_agent.ibkr import client as client_mod
    from tests.test_ibkr_equity import connected, make, run

    async def go():
        ib, c = make()
        await connected(c)
        log = []
        _wire(ib, log)
        assert client_mod._DISPATCH_GATE.get() is None
        await c._refresh_open()
        await c._load_completed()
        await c._positions()
        await c._journal_executions()
        await c.reconcile_session_close(stop=lambda: True)
        assert client_mod._DISPATCH_GATE.get() is None          # reset after the call
        await c._positions()
        await c.aclose()
        return log
    assert run(go()) == ["reqAllOpenOrdersAsync", "reqCompletedOrdersAsync", "reqPositionsAsync",
                         "reqExecutionsAsync", "reqPositionsAsync"]


def test_h1_a_stop_returns_none_before_any_further_read():
    reads = []

    def count(ib, c):
        real = c._journal_executions

        async def counted(**kw):
            reads.append("x")
            return await real(**kw)
        c._journal_executions = counted
    got, rows, sent = _recon(patch=count, stop=lambda: True)
    assert (got, rows, sent, reads) == ("none", [], 0, [])


def test_h4_h5_only_an_after_close_stamp_reads_back_as_session_covered():
    seen = {}

    def read_back(ib, c):
        seen["v"] = c.session_close_stamped(date(2026, 11, 24))
    got, _rows, _ = _recon(then=read_back)
    assert got == "after_close" and seen["v"] is True
    got, _rows, _ = _recon(at=datetime(2026, 11, 24, 20, 0, tzinfo=timezone.utc), then=read_back)
    assert got == "pre_close" and seen["v"] is False

    def broken(ib, c):
        real, c.orders.exec_coverage = c.orders.exec_coverage, None
        seen["v"] = c.session_close_stamped(date(2026, 11, 24))
        c.orders.exec_coverage = real
    _recon(then=broken)
    assert seen["v"] is None
