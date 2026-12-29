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
            assert any(a[0] == "critical" and "own SELL held" in a[1] for a in alerts)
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


def test_w8h_failed_reblock_write_still_blocks_the_next_sell(tmp_path):
    """C0 released the old SELL; the late exact R29 reaches the write-ahead file but the
    DB re-block write fails: no open reservation exists, yet no next SELL is sent."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        alerts = _alerts(c)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        ib.status(t, "Cancelled", filled=0)
        await c.submit_order(_exit(29, "sa-mid"))
        assert len(ib.placed) == 2 and "sa-old" not in c.orders.open_sell_intents()
        ib.status(ib._trades[-1], "Cancelled", filled=0)
        real = c.orders._log_send

        def busy(*a, **k):
            raise __import__("sqlite3").OperationalError("database is locked")

        c.orders._log_send = busy
        ib.status(t, "Cancelled", filled=29)
        c.orders._log_send = real
        try:
            assert c._latch_failed
            assert any(a[0] == "critical" and "not saved" in a[1] for a in alerts)
            with pytest.raises(BrokerError, match="not saved"):
                await c.submit_order(_exit(29, "sa-third"))
            assert len(ib.placed) == 2
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_w8h_pending_evidence_is_replayed_before_the_sell_guard(tmp_path):
    """The R29 write-ahead file is pending (DB write failed) in a new process whose own
    flag is clean: the SELL guard replays it, the re-block lands, and nothing is sent."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        ib.status(t, "Cancelled", filled=0)
        await c.submit_order(_exit(29, "sa-mid"))
        ib.status(ib._trades[-1], "Cancelled", filled=0)
        real = c.orders._log_send

        def busy(*a, **k):
            raise __import__("sqlite3").OperationalError("database is locked")

        c.orders._log_send = busy
        ib.status(t, "Cancelled", filled=29)
        c.orders._log_send = real
        assert c.orders.pending_latches() == 1
        c._latch_failed = False                 # as if a new process: only the durable file remains
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-third"))
            assert c.orders.pending_latches() == 0
            assert "sa-old" in c.orders.open_sell_intents()            # re-blocked by the replay
            assert len(ib.placed) == 2
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_w8i_risk_repro_2_broker_30_journal_29_releases_nothing():
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            ib.status(t, "Cancelled")
            ib.positions = [Position(LIVE, stock(), 30, 40.0)]         # 1 share nobody journaled
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-29b"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
            assert any(a[0] == "critical" and "own SELL held" in a[1] for a in alerts)
        finally:
            await c.aclose()
    run(go())


def test_w8h_risk_repro_1_latch_tx_raises_before_begin_on_late_r29(tmp_path):
    """Risk repro (1) on 6283273: C0-X legitimate release, then _latch_tx raises before
    BEGIN on the exact late raw 29: pending file 1, no open reservation, no second SELL."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        t.orderStatus.status = "Cancelled"

        async def completed(api_only):
            return [_done(t, 0)]

        ib.reqCompletedOrdersAsync = completed
        c = await _restart(tmp_path, c, ib)
        assert "sa-old" not in c.orders.open_sell_intents()           # the legitimate C0 release

        def boom(**k):
            raise __import__("sqlite3").OperationalError("database is locked")

        c.orders._latch_tx = boom
        ib.status(t, "Cancelled", filled=29)
        del c.orders._latch_tx
        try:
            assert c.orders.pending_latches() == 1
            ib._trades.remove(t)
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 1
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_w8i_completed_zero_journal_29_broker_30_holds():
    """Completed C0, own journal 29, fresh broker 30, no foreign execution:
    the old reservation stays and no second SELL 29 goes out."""
    async def go():
        ib, c, t = await _sell_29()
        try:
            good = _done(t, 0)
            t.orderStatus.status = "Cancelled"

            async def completed(api_only):
                return [good]

            ib.reqCompletedOrdersAsync = completed
            c._raw.clear()
            ib.positions = [Position(LIVE, stock(), 30, 40.0)]
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-29b"))
            assert len(ib.placed) == 1
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def test_w8g_unreadable_evidence_folder_is_pending_not_empty(tmp_path):
    import os
    from decimal import Decimal
    from tests.test_ibkr_w_rulings import _sell_store, AT
    s = _sell_store(tmp_path)
    try:
        real = s._log_send
        s._log_send = lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic disk fault"))
        with pytest.raises(OSError):
            s.latch_sell_cum(perm=900101, client_id=1, order_id=101, filled=Decimal(29), terminal=True, at=AT)
        s._log_send = real
        assert s.pending_latches() == 1
        d = s._latch_wal_dir()
        os.chmod(d, 0)
        try:
            if os.access(d, os.R_OK):          # running as root: permissions are not enforced
                pytest.skip("permissions not enforced for this user")
            with pytest.raises(OSError):
                s.pending_latches()
            with pytest.raises(OSError):
                s.storage_probe()
        finally:
            os.chmod(d, 0o700)
        (d / "x.weird").write_text("1")
        with pytest.raises(OSError):
            s.pending_latches()
    finally:
        s.close()


def test_w8g_storage_probe_creates_and_checks_the_evidence_folder(tmp_path):
    from tests.test_ibkr_w_rulings import _sell_store
    s = _sell_store(tmp_path)
    try:
        d = s._latch_wal_dir()
        assert not d.exists() or d.is_dir()
        s.storage_probe()
        assert d.is_dir() and s.pending_latches() == 0
        (d / "000-1-000001.tmp").write_text("{")          # a half-written record (crash mid-write)
        assert s.pending_latches() == 1 and s.replay_latches() == 1
    finally:
        s.close()


def test_w8f_twin_with_the_same_order_id_and_another_perm_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        try:
            good = _done(t, 0)
            twin = _done(t, 0)
            twin.order.permId = t.order.permId + 900
            twin.orderStatus.permId = twin.order.permId

            async def completed(api_only):
                return [good, twin]

            ib.reqCompletedOrdersAsync = completed
            c._raw.clear()
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
        finally:
            await c.aclose()
    run(go())


def test_w8f_order_and_status_perm_disagreeing_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        try:
            bad = _done(t, 0)
            bad.orderStatus.permId = t.order.permId + 900

            async def completed(api_only):
                return [bad]

            ib.reqCompletedOrdersAsync = completed
            c._raw.clear()
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
        finally:
            await c.aclose()
    run(go())


def _sell_fill(ib, t, qty):
    from tests.ibkr_mini_fake import Execution, Fill
    ex = Execution(execId="0000fill.01", acctNumber=LIVE, side="SLD", shares=qty, price=40.0,
                   permId=t.order.permId, clientId=t.order.clientId, orderId=t.order.orderId, cumQty=qty,
                   orderRef=t.order.orderRef)
    f = Fill(t.contract, ex, None)
    ib.executions.append(f)
    ib.execDetailsEvent.emit(t, f)


def test_w9_liveness_in_session_fill_with_both_ids_releases_automatically():
    """Everyday case: an own SELL fills in-session (status and executions carry orderId and
    permId; positions go flat): released with no hold and no alert."""
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            _sell_fill(ib, t, 29)
            ib.status(t, "Filled", filled=29)
            ib.positions = []
            await c._settle_all()
            assert "sa-exit-29" not in c.orders.open_sell_intents()
            assert not any(k.startswith("sell-held") for k in c.session.entry_blocks)
            assert not any(a[0] == "critical" for a in alerts)
        finally:
            await c.aclose()
    run(go())


def test_w9_liveness_in_session_cancel_releases_and_the_next_sell_goes():
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            ib.status(t, "Cancelled", filled=0)
            await c.submit_order(_exit(29, "sa-exit-29b"))
            assert len(ib.placed) == 2
            assert not any(a[0] == "critical" for a in alerts)
        finally:
            await c.aclose()
    run(go())


def test_w9_after_restart_a_completed_row_without_order_id_holds_with_the_alert(tmp_path):
    """After a restart IBKR's completed orders may carry orderId 0: not exactly attributed,
    so the SELL stays held, new trades pause, and the alert states the stop coverage."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-old"))
        t = ib._trades[-1]
        t.orderStatus.status = "Cancelled"

        async def completed(api_only):
            return [_done(t, 0, order_id=0)]

        ib.reqCompletedOrdersAsync = completed
        ib._trades.remove(t)
        fills, alerts = c.fills, []
        await c.aclose()
        c.orders.close()
        ib.connected = False
        import dataclasses
        from stock_agent.ibkr import client as client_mod
        from stock_agent.ibkr.orders_store import SqliteOrderStore
        from tests.test_ibkr_equity import make, skip_clock
        _, c0 = make()
        c2 = client_mod.IbkrClient(ib=ib, settings=dataclasses.replace(c0.settings, expected_regime="margin_no_borrow",
                                                                       entry_stage=2),
                                   order_store=SqliteOrderStore(tmp_path / "orders.sqlite3"), fill_journal=fills,
                                   poll_s=0.01, clock=lambda: ib.now)
        c2.session.alert = lambda level, title, body, key: alerts.append((level, title, body))
        skip_clock(c2)
        assert await c2.connect()
        await c2.get_account()
        try:
            assert "sa-old" in c2.orders.open_sell_intents()
            assert any(k == f"sell-held:{SPYX_CON}" for k in c2.session.entry_blocks)
            held = [a for a in alerts if a[0] == "critical" and "own SELL held" in a[1]]
            assert len(held) == 1
            body = held[0][2]
            assert "UNCOVERED OR UNVERIFIED EXPOSURE" in body and "clean_boundary" in body and "owner escalation" in body
            assert "restart clears it" in body                     # only as "do not assume"
            with pytest.raises(BrokerError):
                await c2.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 1
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())
