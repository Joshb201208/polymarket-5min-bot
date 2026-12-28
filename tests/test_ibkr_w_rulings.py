import asyncio
import dataclasses

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.orders_store import SendRefused, SqliteOrderStore
from tests.test_ibkr_entry_fence import _exit
from tests.test_ibkr_entry_fence import admitted_test_entry  # noqa: F401 - item 6 admission for the BUY
from tests.test_ibkr_equity import _gateway_marker, make, req, run  # noqa: F401
from tests.test_ibkr_n_rulings import (
    AT, CLEAN, D, SPYX_CON, _backup, _client, _completed_shape, _restart, _restore, _sell_29, _store, _trade,
)


@pytest.fixture(autouse=True)
def marker(_gateway_marker):
    """Use the same synthetic Gateway marker fixture as the project tests."""


def test_w1_mixed_rollback_and_clean_cannot_erase_budget(tmp_path, admitted_test_entry):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        _backup(tmp_path)
        await c.submit_order(req(qty=20, limit_price=50, client_order_id="sa-lost"))  # under the 1250 envelope cap
        _, c2, _ = await _restore(tmp_path, c, lot=0)
        try:
            assert await c2.connect()
            await c2.get_account()
            assert c2.orders.fence_rollback() is not None
            with pytest.raises((BrokerError, ValueError)):
                await c2.entry_stage_action(by="test", clear_rollback=True, clean_boundary=CLEAN)
            assert c2.orders.fence_rollback() is not None
            assert c2._stage() == 1
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


@pytest.mark.parametrize("ref", [None, "sa-w2-old"])
def test_w2_ordinary_clear_cannot_free_inactive_sell_on_restart(tmp_path, ref):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-w2-old"))
        ib.status(ib._trades[-1], "Inactive")
        try:
            c.clear_intents(by="test", client_order_id=ref)
        except (BrokerError, ValueError):
            pass  # either reject or ignore the SELL, never clear it
        ib._trades.clear()  # now omitted by broker; no positive terminal evidence
        c2 = await _restart(tmp_path, c, ib)
        try:
            with pytest.raises(BrokerError):
                await c2.submit_order(_exit(29, "sa-w2-next"))
            assert len(ib.placed) == 1
            assert "sa-w2-old" in c2.orders.open_sell_intents()
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_w3_two_clients_with_stale_id_checks_cannot_duplicate_one_buy(tmp_path, admitted_test_entry):
    async def go():
        ib1, c1 = await _client(tmp_path, stage=2, lot=0)
        ib2, c2 = make()
        c2.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        c2.settings = c2.session.settings = dataclasses.replace(c2.settings, entry_stage=2)
        ready, n = asyncio.Event(), 0
        try:
            assert await c2.connect()
            # risk (b): the write interlock holds a second process that boots while c1 runs
            # (its file says "running"); this test checks the store's atomic guard under it
            assert c2._interlock_hold and "did not close cleanly" in c2._interlock_hold
            c2._interlock_hold = None
            # risk (3): the order gate now uses _release_held()'s RESULT (c2 does not own the
            # record, so it would refuse first); bypassed here only to reach the store guard
            c2._release_held = lambda: None
            c2._fence_why = lambda **_: (None, False)   # hold-all-writes: the send fence, same bypass
            await c2.get_account()
            for c in (c1, c2):
                get = c.get_order_by_client_id

                async def both_checked(ref, get=get):
                    nonlocal n
                    found = await get(ref)
                    n += 1
                    if n == 2:
                        ready.set()
                    await ready.wait()
                    return found

                c.get_order_by_client_id = both_checked
            await asyncio.gather(
                *(c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-same")) for c in (c1, c2)),
                return_exceptions=True,
            )
            assert sum(map(len, (ib1.placed, ib2.placed))) == 1
        finally:
            for c in (c2, c1):
                await c.aclose()
                c.orders.close()
    run(go())


def test_w3_storage_refuses_second_same_conid_sell_under_another_handle(tmp_path):
    a = _store(tmp_path, stage=2, name="orders.sqlite3")
    b = SqliteOrderStore(tmp_path / "orders.sqlite3")
    sell = "SPYX", D(29), SPYX_CON
    try:
        a.record_send("sa-first", client_id=1, submitted_at=AT, qty=29, sell=sell)
        with pytest.raises(SendRefused):
            b.record_send("sa-second", client_id=1, submitted_at=AT, qty=29, sell=sell)
        assert list(b.open_sell_intents()) == ["sa-first"]
    finally:
        b.close()
        a.close()


@pytest.mark.parametrize("wrong_account", ["prior-synthetic-account", ""])
def test_w4_journal_from_wrong_or_blank_account_is_not_current_account_own(tmp_path, wrong_account):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        try:
            c.fills._db.execute("UPDATE execs SET account=?", (wrong_account,))
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-w4"))
            assert ib.placed == []
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_w5_rollback_scan_refuses_own_inactive_omitted_from_all_open(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        try:
            await c.submit_order(_exit(29, "sa-w5-old"))
            ib.status(ib._trades[-1], "Inactive")

            async def omitted():
                return []

            ib.reqAllOpenOrdersAsync = omitted
            with pytest.raises(BrokerError, match="working|unresolved"):
                await c.entry_stage_action(by="test", clean_boundary=CLEAN)
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_w5_rollback_scan_refuses_working_order_delivered_after_initial_open_snapshot(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        positions = ib.reqPositionsAsync
        late = _trade(c, ref="", qty=1, client_id=0, action="BUY")
        fired = []

        async def changed():
            if not fired:
                fired.append(1)
                ib._trades.append(late)
                ib.status(late, "Submitted")
                ib.orderStatusEvent.emit(late)
            return await positions()

        ib.reqPositionsAsync = changed
        try:
            with pytest.raises(BrokerError, match="chang|working|unresolved|unstable"):
                await c.entry_stage_action(by="test", clean_boundary=CLEAN)
            assert fired
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_n1a_raw_callback_alone_invalidates_proof_before_execution_and_positions():
    async def go():
        ib, c, t = await _sell_29()
        ib.status(t, "Cancelled")
        real = c.own_held_qty
        called = []

        async def held(sym, con=None):
            if not called:
                called.append(1)
                ib.status(t, "Cancelled", filled=29)
            return await real(sym, con)

        c.own_held_qty = held
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-torn-raw"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def test_n1_wrong_client_or_order_identity_cannot_borrow_perm_for_terminal_proof():
    async def go():
        ib, c, t = await _sell_29()
        ib._trades.clear()  # SDK does not recognize the raw callback's order
        ib.wrapper.orderStatus(t.order.orderId + 1, "Cancelled", 0, 29, 0, t.order.permId,
                               0, 0, t.order.clientId + 1, "", 0)
        ib._trades.append(t)
        t.orderStatus.status = "Inactive"
        ib.cancelOrder = lambda order, manualCancelOrderTime="": None   # the U3 cancel gets no answer

        async def omitted():
            return []

        ib.reqAllOpenOrdersAsync = omitted
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-wrong-cid"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def test_w5_a_journal_write_failure_refuses_the_rollback_reconcile(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        try:
            await c.submit_order(_exit(1, "sa-w5-fill"))
            t = ib._trades[-1]
            ib.fill(t, 1, 50.0, "0000w5.01")
            ib.status(t, "Filled", filled=1)

            def broken(*a, **kw):
                raise OSError("synthetic journal write failure")

            c.fills.record_execution = broken
            with pytest.raises(BrokerError, match="fill journal write failed"):
                await c.entry_stage_action(by="test", clean_boundary=CLEAN)
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


# ======================================================== W7: cumulative never downgraded; proof per connection

def test_w7_later_raw_cumulative_must_not_override_contradictory_positive_completed():
    """Risk's W7 scenario: raw Cancelled/29 and a positive completed row 29 are read, then
    a later raw Cancelled/0 arrives while executions lag: no second SELL 29."""
    async def go():
        ib, c, t = await _sell_29()
        ib.status(t, "Cancelled", filled=29)
        done = _completed_shape(t, "Cancelled")

        async def completed(api_only):
            return [done]

        ib.reqCompletedOrdersAsync = completed
        assert await c._load_completed()
        ib.status(t, "Cancelled", filled=0)
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-regressing-raw"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def _completed_only(c, ib, t, filled):
    """A completed-orders row with cumulative ``filled`` and no raw callback in memory."""
    t.orderStatus.filled = filled
    done = _completed_shape(t, "Cancelled")

    async def completed(api_only):
        return [done]
    ib.reqCompletedOrdersAsync = completed
    c._raw.clear()


def test_w7_a_positive_completed_row_outranks_a_newer_raw_zero_whatever_the_arrival_order():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _completed_only(c, ib, t, 29)
            assert await c._load_completed()
            ib.status(t, "Cancelled", filled=0)        # newer by arrival, never saw 29 itself
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
        finally:
            await c.aclose()
    run(go())


def test_w7_b_a_cached_completed_proof_is_not_trusted_after_a_reconnect():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _completed_only(c, ib, t, 0)
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is not None   # this connection
            c.session.connection_generation += 1       # reconnected; the new query has no answer

            async def unanswered(api_only):
                return None
            ib.reqCompletedOrdersAsync = unanswered
            assert not await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
            assert not c._completed_terminal(t)
        finally:
            await c.aclose()
    run(go())


# risk W7 standalone cases

def test_w7_stale_completed_cache_cannot_prove_terminal_after_reconnect_and_empty_read():
    async def go():
        ib, c, t = await _sell_29()
        ib.status(t, "Cancelled")
        assert await c._load_completed()
        assert c._terminal_proof("sa-exit-29", t.contract.conId, set()) is not None
        c.session._bump("synthetic Gateway restored")

        async def no_row(api_only):
            return []

        ib.reqCompletedOrdersAsync = no_row
        try:
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", t.contract.conId, set()) is None
        finally:
            await c.aclose()
    run(go())


def test_w7_regressing_raw_cumulative_alone_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        ib.status(t, "Cancelled", filled=29)
        ib.status(t, "Cancelled", filled=0)
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-regressing-raw"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def test_w7_regressing_completed_cumulative_alone_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        c.session._bump("synthetic Gateway restored")  # previous-session raw ACKs cannot prove this order
        t.orderStatus.status = "Cancelled"  # only completed reads are the positive server evidence
        t.orderStatus.filled = 29
        assert await c._load_completed()
        t.orderStatus.filled = 0
        assert await c._load_completed()
        try:
            assert c._terminal_proof("sa-exit-29", t.contract.conId, set()) is None
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


# ======================================================== W8: durable cumulative latch

def _sell_store(tmp_path):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    s.fence_operator(by="operator", at=AT, set_stage=2)
    s.record_send("sa-l-1", client_id=1, submitted_at=AT, qty=29, sell=("SPYX", 29, SPYX_CON), symbol="SPYX",
                  con_id=SPYX_CON)
    s.record_ids("sa-l-1", order_id=101, perm_id=900101)
    return s


def test_w8_latch_is_exactly_attributed_and_never_lowered(tmp_path):
    from decimal import Decimal
    s = _sell_store(tmp_path)
    try:
        # another order (wrong client, wrong perm, wrong conId) never poisons this one
        assert s.latch_sell_cum(perm=900101, client_id=2, order_id=101, filled=Decimal(9), terminal=True, at=AT) is None
        assert s.latch_sell_cum(perm=900999, client_id=1, order_id=0, filled=Decimal(9), terminal=True, at=AT) is None
        assert s.latch_sell_cum(perm=900101, client_id=1, order_id=101, filled=Decimal(9), terminal=True, at=AT,
                                con_id=5) is None
        assert s.sell_cum_latch("sa-l-1") is None
        assert s.latch_sell_cum(perm=900101, client_id=1, order_id=0, filled=Decimal(29), terminal=True,
                                at=AT) == {"ref": "sa-l-1", "reblocked": False}
        assert s.latch_sell_cum(perm=0, client_id=1, order_id=101, filled=Decimal(0), terminal=True,
                                at=AT) == {"ref": "sa-l-1", "reblocked": False}
        assert s.sell_cum_latch("sa-l-1") == {"max": 29, "term_min": 0, "term_max": 29}   # sticky conflict
    finally:
        s.close()


def test_w8_latch_survives_an_orders_only_restore(tmp_path):
    """Risk W8b: a backup taken after the send but before the fill evidence has the same
    send sequence and dollars; the latch is in the sidecar, so the restore is seen and the
    clear merges it back."""
    from decimal import Decimal
    s = _sell_store(tmp_path)
    s.close()
    _backup(tmp_path)
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    assert s.latch_sell_cum(perm=900101, client_id=1, order_id=101, filled=Decimal(29), terminal=True, at=AT)
    s.close()
    import os
    import shutil
    for side in ("", "-wal", "-shm"):
        p = tmp_path / f"orders.sqlite3{side}"
        if p.exists():
            os.remove(p)
    shutil.copy(tmp_path / "backup", tmp_path / "orders.sqlite3")
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    try:
        assert s.sell_cum_latch("sa-l-1") is None
        assert s.fence_rollback() is not None                     # the restore is seen
        s.fence_operator(by="operator", at=AT, clear_rollback=True)
        assert s.sell_cum_latch("sa-l-1") == {"max": 29, "term_min": 29, "term_max": 29}
    finally:
        s.close()


def test_w8_a_failed_latch_write_holds_every_automatic_release():
    async def go():
        ib, c, t = await _sell_29()
        try:
            def broken(**kw):
                raise OSError("synthetic latch write failure")

            c.orders.latch_sell_cum = broken
            ib.status(t, "Cancelled")                     # genuine raw Cancelled, 0 filled
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-after-broken-latch"))
            assert len(ib.placed) == 1
        finally:
            await c.aclose()
    run(go())


def test_w8_consistent_zero_still_releases_and_latches():
    async def go():
        ib, c, t = await _sell_29()
        try:
            ib.status(t, "Cancelled")
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is not None
            assert c.orders.sell_cum_latch("sa-exit-29") == {"max": 0, "term_min": 0, "term_max": 0}
        finally:
            await c.aclose()
    run(go())


# ======================================================== test_harness items on the W7 head

@pytest.mark.parametrize("extra", [{"set_stage": 1}, {"reset_cumulative": True}])
def test_th1_clear_rollback_with_another_action_is_refused_before_any_effect(tmp_path, extra):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        calls = []
        real = ib.reqAllOpenOrdersAsync

        async def counted():
            calls.append(1)
            return await real()
        ib.reqAllOpenOrdersAsync = counted
        try:
            with pytest.raises(ValueError, match="own operator action"):
                await c.entry_stage_action(by="test", clear_rollback=True, **extra)
            assert calls == []
        finally:
            await c.aclose()
            c.orders.close()
    run(go())
    s = _store(tmp_path, stage=2, name="th1.sqlite3")
    try:
        with pytest.raises(ValueError, match="own operator action"):
            s.fence_operator(by="operator", at=AT, clear_rollback=True, **extra)
    finally:
        s.close()


@pytest.mark.parametrize("what", ["positions", "activities"])
def test_th2_an_unanswered_inventory_read_is_unknown_not_empty(what):
    async def go():
        ib, c = await _client(stage=2, lot=29)
        try:
            async def unanswered(*a, **kw):
                return None
            if what == "positions":
                ib.reqPositionsAsync = unanswered
                with pytest.raises(BrokerError, match="unknown, not empty"):
                    await c.get_positions()
            else:
                ib.reqExecutionsAsync = unanswered
                with pytest.raises(BrokerError, match="unknown, not empty"):
                    await c.get_activities()
        finally:
            await c.aclose()
    run(go())


def test_th4_the_inactive_alert_says_when_the_cancel_was_not_sent():
    async def go():
        ib, c, t = await _sell_29()
        said = []
        real = c.session._say
        c.session._say = lambda level, title, body, key=None: (said.append(body), real(level, title, body, key))

        def refused(order, manualCancelOrderTime=""):
            raise RuntimeError("synthetic cancel refusal")
        ib.cancelOrder = refused
        ib.status(t, "Inactive")
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-th4"))
            text = " ".join(b for b in said if "Inactive" in b)
            assert "The cancel was NOT sent" in text and "A cancel was sent" not in text
        finally:
            await c.aclose()
    run(go())
