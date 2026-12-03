import asyncio
import dataclasses

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.orders_store import SendRefused, SqliteOrderStore
from tests.test_ibkr_entry_fence import _exit
from tests.test_ibkr_equity import _gateway_marker, make, req, run  # noqa: F401
from tests.test_ibkr_n_rulings import (
    AT, CLEAN, D, SPYX_CON, _backup, _client, _restart, _restore, _sell_29, _store, _trade,
)


@pytest.fixture(autouse=True)
def marker(_gateway_marker):
    """Use the same synthetic Gateway marker fixture as the project tests."""


def test_w1_mixed_rollback_and_clean_cannot_erase_budget(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        _backup(tmp_path)
        await c.submit_order(req(qty=29, limit_price=50, client_order_id="sa-lost"))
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


def test_w3_two_clients_with_stale_id_checks_cannot_duplicate_one_buy(tmp_path):
    async def go():
        ib1, c1 = await _client(tmp_path, stage=2, lot=0)
        ib2, c2 = make()
        c2.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        c2.settings = c2.session.settings = dataclasses.replace(c2.settings, entry_stage=2)
        ready, n = asyncio.Event(), 0
        try:
            assert await c2.connect()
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
