"""W8b-2 / W8d / W8e / W8f / W8g regressions (risk rulings on f3d4cd6). Synthetic data only."""

import copy

import pytest

from stock_agent.broker import BrokerError
from tests.ibkr_mini_fake import OrderStatus, Position, Trade
from tests.test_ibkr_entry_fence import _alerts, _exit
from tests.test_ibkr_equity import LIVE, _gateway_marker, run, stock  # noqa: F401
from tests.test_ibkr_n_rulings import SPYX_CON, _backup, _client, _restart, _restore, _sell_29


@pytest.fixture(autouse=True)
def marker(_gateway_marker):
    """Use the same synthetic Gateway marker fixture as the project tests."""


def _done(t, n, *, order_id=None):
    o = copy.copy(t.order)
    o.filledQuantity = float(n)
    if order_id is not None:
        o.orderId = order_id
    return Trade(t.contract, o, OrderStatus(orderId=o.orderId, status="Cancelled", permId=o.permId), [], [])


def test_w8b2_restore_then_resync_keeps_the_rollback_and_the_29(tmp_path):
    """Backup after the SELL, raw Cancelled/29 latched, orders-only restore, real connect
    resync answering completed Cancelled/0: the rollback stays, nothing is released or
    sent; after the audited clear the 29 is back and the SELL is still held."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        _backup(tmp_path)
        ib.status(t, "Cancelled", filled=29)
        assert c.orders.sell_cum_latch("sa-old")["max"] == 29
        ib2, c2, alerts = await _restore(tmp_path, c, lot=29)

        async def completed(api_only):
            return [_done(t, 0)]

        ib2.reqCompletedOrdersAsync = completed
        try:
            assert await c2.connect()
            await c2.get_account()
            assert c2.orders.fence_rollback() is not None          # not cleared by the latch write
            assert c2.orders.pending_latches() >= 1                  # the 0 waits (write-ahead file)
            assert c2._terminal_proof("sa-old", SPYX_CON, set()) is None
            with pytest.raises(BrokerError):
                await c2.submit_order(_exit(29, "sa-next"))
            assert ib2.placed == []
            await c2.entry_stage_action(by="operator", clear_rollback=True)
            assert c2.orders.fence_rollback() is None
            latch = c2.orders.sell_cum_latch("sa-old")
            assert latch["max"] == 29                                 # never lowered by the replayed 0
            assert c2._terminal_proof("sa-old", SPYX_CON, set()) is None
            assert not await c2.resolve_sell("sa-old", by="operator")
            assert "sa-old" in c2.orders.open_sell_intents()
            with pytest.raises(BrokerError):
                await c2.submit_order(_exit(29, "sa-next2"))
            assert ib2.placed == []
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_w8f_a_present_conflicting_order_id_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        try:
            good = _done(t, 0)

            async def completed(api_only):
                return [good]

            ib.reqCompletedOrdersAsync = completed
            c._raw.clear()
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is not None    # sanity: exact C0
            c.session.connection_generation += 1
            bad = _done(t, 0, order_id=t.order.orderId + 900)

            async def completed2(api_only):
                return [bad]

            ib.reqCompletedOrdersAsync = completed2
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 1
        finally:
            await c.aclose()
    run(go())


def test_w8f_a_conflicting_order_id_on_the_trade_itself_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        try:
            ib.status(t, "Cancelled", filled=0)
            twin = copy.copy(t)
            twin.order = copy.copy(t.order)
            twin.order.orderId = t.order.orderId + 900      # same perm/ref/client, other orderId
            ib._trades.append(twin)
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
        finally:
            await c.aclose()
    run(go())


def test_w8g_restart_after_a_failed_latch_write_does_not_release(tmp_path):
    """The DB write of the 29 fails (write-ahead file written first), the process
    restarts, the broker replays only completed Cancelled/0: the 29 is replayed from the
    write-ahead file first, so nothing is released and no second SELL is sent."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        alerts = _alerts(c)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        real = c.orders._log_send

        def busy(*a, **k):
            raise __import__("sqlite3").OperationalError("database is locked")

        c.orders._log_send = busy
        ib.status(t, "Cancelled", filled=29)
        c.orders._log_send = real
        assert c._latch_failed
        assert any(a[0] == "critical" and "not saved" in a[1] for a in alerts)
        assert not any("restart" in a[2].lower() and "safe" in a[2].lower() for a in alerts)
        t.orderStatus.status = "Cancelled"

        async def completed(api_only):
            return [_done(t, 0)]

        ib.reqCompletedOrdersAsync = completed
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert c2.orders.sell_cum_latch("sa-old")["max"] == 29
            assert c2._terminal_proof("sa-old", SPYX_CON, set()) is None
            with pytest.raises(BrokerError):
                await c2.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 1
            assert "sa-old" in c2.orders.open_sell_intents()
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


@pytest.mark.parametrize("executions_fail", [True, False])
def test_w8e_held_29_to_28_after_raw_zero_sends_nothing(executions_fail):
    """Risk repro: raw Cancelled/0, then the broker holds 28 (journal still 29 own): with
    the execution read failing, or with a coherent read that disagrees with the
    positions, the reservation is not released and no SELL 28 goes out."""
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            ib.status(t, "Cancelled")
            ib.positions = [Position(LIVE, stock(), 28, 40.0)]
            if executions_fail:
                async def boom(execFilter=None):
                    raise RuntimeError("synthetic executions failure")
                ib.reqExecutionsAsync = boom
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(28, "sa-exit-28"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
            assert any(a[0] == "critical" and "not released" in a[1] for a in alerts)
        finally:
            await c.aclose()
    run(go())


def test_w8d_reblock_alert_names_escalation(tmp_path):
    """C0, release, then R29 for the released SELL: re-blocked, critical alert, no send."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        alerts = _alerts(c)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        ib.status(t, "Cancelled", filled=0)
        await c.submit_order(_exit(29, "sa-mid"))      # consistent zero: released, second SELL out
        assert len(ib.placed) == 2
        ib.status(t, "Cancelled", filled=29)           # the released SELL now reports 29
        try:
            assert "sa-old" in c.orders.open_sell_intents()
            assert any(a[0] == "critical" and "reported different fills" in a[1] for a in alerts)
            ib.status(ib._trades[-1], "Cancelled", filled=0)
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-third"))
            assert len(ib.placed) == 2
        finally:
            await c.aclose()
            c.orders.close()
    run(go())
