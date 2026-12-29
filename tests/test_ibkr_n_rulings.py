"""Lead rulings N1-N6, U1-U4 and should-fixes (a)-(f) on the 6832b85 review: sell terminal
proof, contract identity, the release stage cap, the rollback guard, unknown-is-never-empty,
durability order, storage probes and the Inactive SELL.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import client as client_mod
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.entry_fence import FenceRefused
from stock_agent.ibkr.ib_types import Contract, Order
from stock_agent.ibkr.orders_store import SendRefused, SqliteOrderStore
from tests.ibkr_mini_fake import Execution, Fill, LogEntry, OrderStatus, Position, Trade
from tests.test_ibkr_entry_fence import (DAY3, SPYX_CON, _alerts, _client, _exit, _fo, _sell_29, _store,
                                         _ticket)
from tests.test_ibkr_entry_fence import admitted_test_entry  # noqa: F401 - item 6 admission for the BUY
from tests.test_ibkr_equity import LIVE, _gateway_marker, make, own_lot, req, run, skip_clock, stock  # noqa: F401

D = Decimal
AT = datetime(2026, 12, 3, 15, tzinfo=timezone.utc)
CLEAN = {"resubmit_off": True, "no_queued_orders": True, "session_reconciled": True}


def _trade(c, *, ref, qty, status="Submitted", perm=990001, order_id=1, client_id=None, con=SPYX_CON,
           action="SELL"):
    """A broker order already at IBKR (synthetic), in the mini fake's shape."""
    cid = c.settings.client_id if client_id is None else client_id
    o = Order(orderId=order_id, clientId=cid, permId=perm, action=action, totalQuantity=qty, orderType="LMT",
              lmtPrice=40.0, tif="DAY", orderRef=ref, account=LIVE)
    t = Trade(stock(con=con), o, OrderStatus(order_id, status, 0, qty, 0, perm, cid))
    t.log.append(LogEntry(AT, status))
    return t


def _backup(tmp_path, name="backup"):
    src, dst = sqlite3.connect(str(tmp_path / "orders.sqlite3")), sqlite3.connect(str(tmp_path / name))
    src.backup(dst)
    src.close()
    dst.close()


async def _restore(tmp_path, c, *, lot=29, name="backup"):
    """Close, put the older orders DB back under the CURRENT sidecar, start a new process."""
    await c.aclose()
    c.orders.close()
    for side in ("", "-wal", "-shm"):
        p = tmp_path / f"orders.sqlite3{side}"
        if p.exists():
            os.remove(p)
    shutil.copy(tmp_path / name, tmp_path / "orders.sqlite3")
    ib2, c2 = make()
    c2.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    c2.settings = c2.session.settings = dataclasses.replace(c2.settings, expected_regime="margin_no_borrow", entry_stage=2)
    alerts = _alerts(c2)
    own_lot(c2, ib2, lot)
    return ib2, c2, alerts


async def _restart(tmp_path, c, ib, *, stage=2):
    """A new process on the same gateway, orders DB and fill journal."""
    fills = c.fills
    await c.aclose()
    c.orders.close()
    ib.connected = False
    _, c0 = make()
    c2 = client_mod.IbkrClient(ib=ib, settings=dataclasses.replace(c0.settings, expected_regime="margin_no_borrow",
                                                                   entry_stage=stage),
                               order_store=SqliteOrderStore(tmp_path / "orders.sqlite3"), fill_journal=fills,
                               poll_s=0.01, clock=lambda: ib.now)
    skip_clock(c2)
    assert await c2.connect()
    await c2.get_account()
    return c2


def _completed_shape(t, status):
    """ib_async 2.1.0 after a reconnect: the Trade is rebuilt from completedOrder with
    OrderStatus(orderId, status) (filled 0, no log); the cumulative is Order.filledQuantity."""
    o = copy.copy(t.order)
    o.filledQuantity = float(t.orderStatus.filled)
    return Trade(t.contract, o, OrderStatus(orderId=o.orderId, status=status, permId=o.permId), [], [])


# ======================================================== N1: sell terminal proof (MF1)

def test_n1_mf1_a_202_and_absence_is_no_proof_a_raw_cancelled_is():
    """Risk MF1: own 29, SELL 29, only an error 202 (local Cancelled, filled 0), no open
    orders, positions 29: a second SELL 29 reached the socket."""
    async def go():
        ib, c, t = await _sell_29()
        t.log.append(LogEntry(ib.now, "Cancelled", "Order Canceled", 202))
        t.orderStatus.status = "Cancelled"                  # ib_async's local write for error 202
        assert t not in await ib.reqAllOpenOrdersAsync() and ib.positions[0].position == 29
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29b"))
        assert len(ib.placed) == 1 and "sa-exit-29" in c.orders.open_sell_intents()
        ib.status(t, "Cancelled")                           # the raw server orderStatus
        await c.submit_order(_exit(qty=29, cid="sa-exit-29c"))
        assert len(ib.placed) == 2 and "sa-exit-29" not in c.orders.open_sell_intents()
        await c.aclose()
    run(go())


def test_n1_an_sdk_status_without_a_raw_callback_is_no_proof():
    async def go():
        ib, c, t = await _sell_29()
        t.orderStatus.status = "Cancelled"                  # mutable SDK state only
        t.log.append(LogEntry(ib.now, "Cancelled"))
        ib._trades.remove(t)
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29b"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_n1_a_raw_terminal_for_another_conid_or_account_is_no_proof():
    async def go():
        ib, c, t = await _sell_29()
        t.contract = stock(con=7)                           # the order is not the contract reserved
        ib.status(t, "Cancelled")
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29b"))
        t.contract, t.order.account = stock(), "U0000002"
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29c"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_n1_wait_terminal_without_proof_stays_pending_with_a_critical_alert():
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        t.log.append(LogEntry(ib.now, "Cancelled", "Order Canceled", 202))
        t.orderStatus.status = "Cancelled"
        o = await c.wait_terminal(str(t.order.permId), timeout_s=0.02, poll_s=0.01)
        assert o.status == "pending_proof"
        assert any(a[0] == "critical" and "not proven" in a[1] for a in alerts)
        await c.aclose()
    run(go())


# ======================================================== U4: reconnect shapes

@pytest.mark.parametrize("case", ["cancel_zero_fill", "partial_then_cancel", "filled"])
def test_u4_reconnect_mid_exit_with_the_ib_async_completed_order_shape(tmp_path, case):
    """test_harness probe: after a restart the SELL exists only as a completed-orders row
    (OrderStatus.filled 0); the cumulative comes from Order.filledQuantity."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=10)
        await c.submit_order(_exit(qty=10, cid="sa-rc-1"))
        t = ib._trades[-1]
        if case == "partial_then_cancel":
            ib.fill(t, 4, 50.0, "0000rca.01")
            ib.status(t, "Cancelled")
            ib.positions = [Position(LIVE, stock(), 6, 40.0)]
        elif case == "filled":
            ib.fill(t, 10, 50.0, "0000rcb.01")
            ib.positions = []
        else:
            ib.status(t, "Cancelled")
        ib._trades[:] = [x for x in ib._trades if x is not t] + [_completed_shape(t, t.orderStatus.status)]
        c2 = await _restart(tmp_path, c, ib)
        assert "sa-rc-1" not in c2.orders.open_sell_intents()      # released at reconnect
        left = {"cancel_zero_fill": 10, "partial_then_cancel": 6, "filled": 0}[case]
        if left:
            await c2.submit_order(_exit(qty=left, cid="sa-rc-2"))
            assert set(c2.orders.open_sell_intents()) == {"sa-rc-2"}
        await c2.aclose()
    run(go())


def test_u4_a_completed_row_without_its_cumulative_is_no_proof(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=10)
        await c.submit_order(_exit(qty=10, cid="sa-rc-1"))
        t = ib._trades[-1]
        ib.fill(t, 4, 50.0, "0000rca.01")
        ib.status(t, "Cancelled")
        shape = _completed_shape(t, "Cancelled")
        shape.order.filledQuantity = 0.0                 # the synthesized 0, not the cumulative 4
        ib._trades[:] = [x for x in ib._trades if x is not t] + [shape]
        c2 = await _restart(tmp_path, c, ib)
        assert "sa-rc-1" in c2.orders.open_sell_intents()
        await c2.aclose()
    run(go())


# ======================================================== N2: contract identity (MF2)

def _own_lot_con(c, ib, qty, con):
    ref = "sa-lot-spyx"
    c.orders.record_intent(ref, client_id=c.settings.client_id, submitted_at=datetime(2026, 11, 2, tzinfo=timezone.utc),
                           qty=qty)
    c.orders.record_ids(ref, order_id=900, perm_id=900900)
    ex = Execution(execId="0000lot.SPYX", time=datetime(2026, 11, 2, 15, tzinfo=timezone.utc), acctNumber=LIVE,
                   side="BOT", shares=qty, price=40.0, permId=900900, clientId=c.settings.client_id, orderId=900,
                   cumQty=qty, orderRef=ref)
    c.fills.record_execution(stock(con=con), ex)
    ib.positions = [Position(LIVE, stock(con=con), qty, 40.0)]


def test_n2_mf2_shares_of_another_conid_are_not_the_qualified_contract():
    """Risk MF2: own 29 SPYX under conId 5 while the order qualifies as 1340."""
    async def go():
        ib, c = make()
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow", entry_stage=2)
        _own_lot_con(c, ib, 29, 5)
        assert await c.connect()
        await c.get_account()
        await c.entry_stage_action(by="operator", set_stage=2)
        with pytest.raises(BrokerError, match="beyond the shares the bot owns"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_n2_every_sell_consumes_a_fresh_all_client_open_orders_read():
    async def go():
        ib, c = await _client(stage=2, lot=2)
        alerts = _alerts(c)
        foreign = _trade(c, ref="", qty=2, client_id=0, perm=990777, order_id=0)
        calls = []
        real = ib.reqAllOpenOrdersAsync

        async def listed():
            calls.append(1)
            return await real() + [foreign]            # only the fresh read knows it
        ib.reqAllOpenOrdersAsync = listed
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=2, cid="sa-exit-2"))
        assert calls and ib.placed == []
        assert any(a[0] == "critical" and "foreign SELL" in a[1] for a in alerts)

        async def unknown():
            return None
        ib.reqAllOpenOrdersAsync = unknown              # N5: no answer is not "none"
        with pytest.raises(BrokerError, match="unknown, not empty"):
            await c.submit_order(_exit(qty=2, cid="sa-exit-3"))
        assert ib.placed == []
        await c.aclose()
    run(go())


# ======================================================== N5: unknown is never empty (MF5)

@pytest.mark.parametrize("read", ["reqPositionsAsync", "reqAllOpenOrdersAsync"])
def test_n5_mf5_an_unanswered_inventory_read_refuses_a_stage_2_buy_and_a_sell(read):
    """Risk MF5: reqPositionsAsync returning None admitted a stage 2 BUY."""
    async def go():
        ib, c = await _client(stage=2, lot=2)

        async def none():
            return None
        setattr(ib, read, none)
        with pytest.raises(BrokerError, match="unknown, not empty"):
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-buy-1"))
        with pytest.raises(BrokerError, match="unknown, not empty"):
            await c.submit_order(_exit(qty=1, cid="sa-exit-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_n5_an_unanswered_completed_or_executions_read_is_not_empty():
    async def go():
        ib, c = await _client(stage=2, lot=2)

        async def none(*_a):
            return None
        ib.reqCompletedOrdersAsync = none
        c._completed_known = False
        assert await c._load_completed() is False and c._completed_known is False
        ib.reqExecutionsAsync = none
        with pytest.raises(BrokerError, match="unknown, not empty"):
            await c._journal_executions()
        await c.aclose()
    run(go())


# ======================================================== N1a: one coherent proof

def test_n1a_a_late_execution_during_the_proof_releases_nothing_from_the_torn_read():
    async def go():
        ib, c, t = await _sell_29()
        ib.status(t, "Cancelled")                       # raw: cancelled, filled 0
        real = c.own_held_qty
        late = []

        async def held(symbol, con=None):
            if not late:                               # the old SELL's late fill lands mid-proof
                late.append(1)
                t.orderStatus.filled = 1
                ex = Execution(execId="0000late.01", acctNumber=LIVE, side="SLD", shares=1, price=50.0,
                               permId=t.order.permId, clientId=t.order.clientId, orderId=t.order.orderId,
                               cumQty=1, orderRef="sa-exit-29")
                ib.execDetailsEvent.emit(t, Fill(t.contract, ex, None))
                ib.positions = [Position(LIVE, stock(), 28, 40.0)]
            return await real(symbol, con)
        c.own_held_qty = held
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=28, cid="sa-exit-28"))
        assert "sa-exit-29" in c.orders.open_sell_intents() and len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_n1a_a_contract_change_between_proof_and_socket_proves_again_bounded():
    async def go():
        ib, c = await _client(stage=2, lot=2)
        alerts = _alerts(c)
        real = c.get_order_by_client_id
        n = []

        async def bump_once(ref):
            n.append(ref)
            if len(n) == 1:
                c._bump_con(stock())
            return await real(ref)
        c.get_order_by_client_id = bump_once
        await c.submit_order(_exit(qty=1, cid="sa-exit-1"))
        assert len(n) == 2 and len(ib.placed) == 1
        ib.status(ib._trades[-1], "Cancelled")

        async def bump_always(ref):
            c._bump_con(stock())
            return await real(ref)
        c.get_order_by_client_id = bump_always
        with pytest.raises(BrokerError, match="changed after the sell proof"):
            await c.submit_order(_exit(qty=1, cid="sa-exit-2"))
        assert len(ib.placed) == 1
        assert any(a[0] == "critical" and "not stable" in a[1] for a in alerts)
        await c.aclose()
    run(go())


def test_n6_a_late_correction_voids_sell_sizing_taken_before_it():
    async def go():
        ib, c = await _client(stage=2, lot=29)
        real = c.get_order_by_client_id
        fired = []

        async def correct(ref):                         # after the proof, before the socket
            if not fired:
                fired.append(1)
                ex = Execution(execId="0000lot.1", time=datetime(2026, 11, 2, 15, tzinfo=timezone.utc),
                               acctNumber=LIVE, side="BOT", shares=20, price=40.0, permId=900900,
                               clientId=c.settings.client_id, orderId=900, cumQty=20, orderRef="sa-lot-spyx")
                ib.execDetailsEvent.emit(None, Fill(stock(), ex, None))
                ib.positions = [Position(LIVE, stock(), 20, 40.0)]
            return await real(ref)
        c.get_order_by_client_id = correct
        with pytest.raises(BrokerError, match="beyond the shares the bot owns"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29"))
        assert ib.placed == []
        await c.aclose()
    run(go())


# ======================================================== N3: the release stage cap (MF3)

def test_n3_production_cap_is_2_and_stage_3_is_unavailable(monkeypatch):
    """Lead (3 Dec 2026) shipped stage 1 only; the Stage 2 fast path (28 Dec 2026) raises the
    cap to 2. Stage 3 stays unavailable: a DB left at 3 acts as 2."""
    monkeypatch.setattr(entry_fence, "STAGE_CAP", entry_fence.fresh_state.production_cap)
    assert entry_fence.STAGE_CAP == 2
    with pytest.raises(ValueError, match="hard cap: stage 2"):
        entry_fence.operator_action(entry_fence.fresh_state(), set_stage=3)
    assert entry_fence.effective_stage({**entry_fence.fresh_state(), "stage": 3}, 3) == 2


def test_n3_mf3_no_replace_option_or_stage_3_while_the_cap_is_2(monkeypatch):
    """Risk MF3 (a queued stage 3 replace crossing a downgrade) cannot arise: with the
    release cap at 2 every modify and option write is refused, also right before the socket."""
    async def go():
        ib, c = await _client(stage=3, durable=3, lot=2)
        stop = await c.submit_order(req(side="sell", qty=2, position_intent="sell_to_close", type="stop",
                                        stop_price=40.0, limit_price=None, time_in_force="gtc",
                                        client_order_id="sa-stop-1"))
        n = len(ib.placed)
        real = c._settle_sells

        async def downgrade(symbol, con):               # the cap drops while the replace is in flight
            out = await real(symbol, con)
            monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
            return out
        c._settle_sells = downgrade
        with pytest.raises(BrokerError, match="modification is off below stage 3"):
            await c.replace_order(stop.id, stop_price=39.0)
        assert len(ib.placed) == n and ib._trades[-1].order.auxPrice == 40.0
        assert c._stage() == 2
        with pytest.raises(BrokerError, match="options are off"):
            c._option_write_gate("exercise")
        with pytest.raises(ValueError, match="hard cap"):
            await c.entry_stage_action(by="operator", set_stage=3)
        await c.aclose()
    run(go())


# ======================================================== N4 / N4a / N4b: rollback (MF4)

def test_n4_mf4_an_older_db_under_the_current_sidecar_sends_nothing_until_cleared(tmp_path):
    """Risk MF4: snapshot the DB, send SELL 29, reopen the old DB with the current sidecar:
    a second SELL 29 reached the socket."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        _backup(tmp_path)
        await c.submit_order(_exit(qty=29, cid="sa-exit-29"))
        assert len(ib.placed) == 1
        ib2, c2, alerts = await _restore(tmp_path, c)
        t2 = _trade(c2, ref="sa-exit-29", qty=29)       # the first SELL is still working at IBKR
        ib2._trades.append(t2)
        assert await c2.connect()
        await c2.get_account()
        assert c2.orders.fence_rollback() is not None
        assert any(a[0] == "critical" and "rolled back" in a[1] for a in alerts)
        # risk on 335cbf1 (1) addendum: a rollback at start holds EVERY write in this process
        with pytest.raises(BrokerError, match="ambiguous.*own cancels too"):
            await c2.submit_order(_exit(qty=29, cid="sa-exit-29b"))
        with pytest.raises(BrokerError, match="ambiguous.*own cancels too"):
            await c2.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-buy-1"))
        with pytest.raises(BrokerError, match="working order"):       # needs zero working orders
            await c2.entry_stage_action(by="operator", clear_rollback=True)
        assert ib2.placed == []
        ib2.status(t2, "Cancelled")                     # the operator cancels it at IBKR
        st = await c2.entry_stage_action(by="operator", clear_rollback=True)
        assert st["stage"] == 1 and st["ticket"] is None
        # N4a: empty lists and positions do not release the lost identity
        assert [q["client_order_id"] for q in c2.orders.quarantined()] == ["sa-exit-29"]
        with pytest.raises(BrokerError, match="own cancels too"):    # held (the lost id stays quarantined)
            await c2.submit_order(_exit(qty=29, cid="sa-exit-29c"))
        assert ib2.placed == []
        # W9 (step-back): a lost-send identity is never auto-released from ref-only evidence;
        # resolve_sell refuses, only the audited clean_boundary declaration releases it
        assert not await c2.resolve_sell("sa-exit-29", by="operator")
        assert [q["client_order_id"] for q in c2.orders.quarantined()] == ["sa-exit-29"]
        assert ib2.placed == []
        await c2.entry_stage_action(by="operator", clean_boundary=CLEAN)
        assert c2.orders.quarantined() == []
        with pytest.raises(BrokerError, match="own cancels too"):       # still held in this process
            await c2.submit_order(_exit(qty=29, cid="sa-exit-29d"))
        assert ib2.placed == []
        # risk on 335cbf1 (1) addendum: the ambiguous-DB hold is durable (post_probe in the
        # record): a restart stays held; only a new empty epoch's bootstrap starts over
        c3 = await _restart(tmp_path, c2, ib2)
        assert "durable all-writes hold" in (c3.post_probe_hold_reason or "")
        with pytest.raises(BrokerError, match="own cancels too"):
            await c3.submit_order(_exit(qty=29, cid="sa-exit-29d"))
        assert ib2.placed == []
        await c3.aclose()
    run(go())


def test_n4b_clear_rollback_keeps_the_dollars_and_stage_2_needs_a_budget_reset(tmp_path):
    s = _store(tmp_path, stage=2, name="orders.sqlite3")
    _backup(tmp_path)
    s.fence_debit(_fo("sa-a", cost=100), at=AT)
    s.close()
    shutil.copy(tmp_path / "backup", tmp_path / "orders.sqlite3")
    for side in ("-wal", "-shm"):
        (tmp_path / f"orders.sqlite3{side}").unlink(missing_ok=True)
    s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
    assert s2.fence_rollback() and s2.fence_state()["stage"] == 1
    with pytest.raises(SendRefused):
        s2.record_send("sa-b", client_id=1, submitted_at=AT, qty=1)
    st = s2.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert D(st["cum_usd"]) == D(100) and st["stage"] == 1 and st["ticket"] is None
    assert "sa-a" in s2.open_intents()                    # the lost debit stays reserved
    with pytest.raises(ValueError, match="budget reset"):
        s2.fence_operator(by="operator", at=AT, set_stage=2)
    with pytest.raises(ValueError):
        s2.fence_operator(by="operator", at=AT, clear_rollback=True)    # nothing left to clear
    s2.fence_operator(by="operator", at=AT, reset_cumulative=True)
    assert s2.fence_operator(by="operator", at=AT, set_stage=2)["stage"] == 2


def test_n4a_a_clean_boundary_needs_the_full_audited_declaration(tmp_path):
    s = _store(tmp_path, stage=2, name="orders.sqlite3")
    _backup(tmp_path)
    s.record_send("sa-x", client_id=1, submitted_at=AT, qty=2, sell=("SPYX", D(2), SPYX_CON))
    s.close()
    shutil.copy(tmp_path / "backup", tmp_path / "orders.sqlite3")
    for side in ("-wal", "-shm"):
        (tmp_path / f"orders.sqlite3{side}").unlink(missing_ok=True)
    s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
    s2.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert [q["client_order_id"] for q in s2.quarantined()] == ["sa-x"]
    assert "sa-x" in s2.open_sell_intents()
    with pytest.raises(SendRefused, match="quarantined"):
        s2.record_send("sa-y", client_id=1, submitted_at=AT, qty=1, sell=("SPYX", D(1), SPYX_CON))
    s2.record_send("sa-z", client_id=1, submitted_at=AT, qty=1)         # other sends are not blocked
    for partial in ({"resubmit_off": True}, dict(CLEAN, no_queued_orders=False)):
        with pytest.raises(ValueError):
            s2.fence_operator(by="operator", at=AT, clean_boundary=partial)
    with pytest.raises(ValueError, match="resolve_sell"):                 # W2: never a SELL on say-so
        s2.clear_intents(by="operator", at=AT, client_order_id="sa-x")
    assert [q["client_order_id"] for q in s2.quarantined()] == ["sa-x"]
    s2.fence_operator(by="operator", at=AT, clean_boundary=CLEAN)
    assert s2.quarantined() == [] and "sa-x" not in s2.open_sell_intents()
    rows = [r[0] for r in s2._db.execute("SELECT client_order_id FROM entry_fence_log")]
    assert any("clean boundary" in r for r in rows)


# ======================================================== N6: durability order and crash windows

def test_n6_a_commit_failure_after_the_sidecar_write_is_outcome_unknown(tmp_path):
    s = _store(tmp_path, stage=2, name="orders.sqlite3")
    real = s._log_send

    def crash(*a, **kw):
        real(*a, **kw)                                    # the sidecar is fsynced ...
        raise RuntimeError("synthetic crash before COMMIT")
    s._log_send = crash
    with pytest.raises(RuntimeError):
        s.record_send("sa-c", client_id=1, submitted_at=AT, qty=2, sell=("SPYX", D(2), SPYX_CON))
    assert s.lookup("sa-c") is None and s.fence_rollback()                # ... the DB never committed
    s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
    with pytest.raises(SendRefused):
        s2.record_send("sa-c", client_id=1, submitted_at=AT, qty=2, sell=("SPYX", D(2), SPYX_CON))
    s2.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert [q["client_order_id"] for q in s2.quarantined()] == ["sa-c"]   # never resent


def test_n6_a_crash_after_commit_before_the_socket_never_resends(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        c.orders.record_send("sa-crash-1", client_id=c.settings.client_id, submitted_at=ib.now, qty=29,
                             sell=("SPYX", D(29), SPYX_CON))      # committed; the socket write never ran
        with pytest.raises(BrokerError):
            await c.submit_order(_exit(qty=29, cid="sa-crash-1"))
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=29, cid="sa-crash-2"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_n6_two_handles_and_duplicate_refs_keep_the_sidecar_monotonic(tmp_path):
    s1 = _store(tmp_path, stage=2, name="orders.sqlite3")
    s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
    s1.record_send("sa-1", client_id=1, submitted_at=AT, qty=1)
    s2.record_send("sa-2", client_id=1, submitted_at=AT, qty=1)
    with pytest.raises(SendRefused, match="never sent twice"):            # W3: a duplicate ref
        s1.record_send("sa-1", client_id=1, submitted_at=AT, qty=1)
    assert s1.fence_rollback() is None and s2.fence_rollback() is None
    hw = json.loads((tmp_path / "orders.sqlite3.hw").read_text())
    seqs = [x["seq"] for x in hw["sends"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs) and hw["seq"] == max(seqs)


def test_n6_the_same_client_order_id_reaches_the_socket_once(admitted_test_entry):
    async def go():
        ib, c = await _client(stage=2, lot=2)
        await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-dup-1"))
        await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-dup-1"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


# ======================================================== U1 / U2: storage at boot

def test_u1_an_unopenable_fill_journal_is_no_boot_exception_and_starts_nothing(monkeypatch, tmp_path):
    from stock_agent.ibkr import fills

    def boom(self, *a, **kw):
        raise sqlite3.OperationalError("attempt to write a readonly database")
    monkeypatch.setattr(fills.FillJournal, "__init__", boom)
    ib, c0 = make()
    c = client_mod.IbkrClient(ib=ib, settings=c0.settings, order_store=SqliteOrderStore(tmp_path / "o.sqlite3"),
                              poll_s=0.01, clock=lambda: ib.now)
    alerts = _alerts(c)
    assert await_(c.connect()) is False
    assert any(a[0] == "critical" and "not started" in a[1] for a in alerts) and not ib.isConnected()


def await_(coro):
    return run(coro)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("which", ["orders", "fills", "sidecar_dir"])
def test_u2_a_read_only_orders_db_journal_or_sidecar_dir_starts_nothing(tmp_path, which):
    from stock_agent.ibkr.fills import FillJournal

    d = tmp_path / "data"
    d.mkdir()
    SqliteOrderStore(d / "orders.sqlite3").close()
    FillJournal(d / "fills.sqlite3").close()
    if which == "orders":
        os.chmod(d / "orders.sqlite3", 0o444)
    elif which == "fills":
        os.chmod(d / "fills.sqlite3", 0o444)
    ib, c0 = make()
    c = client_mod.IbkrClient(ib=ib, settings=c0.settings, order_store=SqliteOrderStore(d / "orders.sqlite3"),
                              fill_journal=FillJournal(d / "fills.sqlite3"), poll_s=0.01, clock=lambda: ib.now)
    if which == "sidecar_dir":
        os.chmod(d, 0o555)
    alerts = _alerts(c)
    try:
        assert run(c.connect()) is False
        assert any(a[0] == "critical" and "not started" in a[1] for a in alerts) and not ib.isConnected()
    finally:
        os.chmod(d, 0o755)


# ======================================================== U3: an Inactive own SELL

def test_u3_an_inactive_sell_gets_a_cancel_and_releases_only_on_broker_proof():
    async def go():
        ib, c = await _client(stage=2, lot=2)
        alerts = _alerts(c)
        await c.submit_order(_exit(qty=2, cid="sa-in-1"))
        t = ib._trades[-1]
        ib.cancelOrder = lambda order, manualCancelOrderTime="": ib.cancelled.append(order.orderId)  # no answer
        ib.status(t, "Inactive")
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=2, cid="sa-in-2"))
        assert ib.cancelled == [t.order.orderId] and len(ib.placed) == 1
        assert any(a[0] == "critical" and "Inactive" in a[1] for a in alerts)
        assert await c.resolve_sell("sa-in-1", by="operator") is False      # no proof yet
        with pytest.raises(ValueError, match="resolve_sell"):                # W2: no say-so path
            c.clear_intents(by="operator", client_order_id="sa-in-1")
        with pytest.raises(BrokerError, match="one live SELL per contract"):  # say-so never releases
            await c.submit_order(_exit(qty=2, cid="sa-in-3"))
        ib.status(t, "Cancelled")                     # the operator cancels it at IBKR
        await c.submit_order(_exit(qty=2, cid="sa-in-4"))
        assert len(ib.placed) == 2
        await c.aclose()
    run(go())


def test_u3_resolve_sell_succeeds_only_with_broker_proof():
    async def go():
        ib, c = await _client(stage=2, lot=2)
        await c.submit_order(_exit(qty=2, cid="sa-in-1"))
        t = ib._trades[-1]
        ib.cancelOrder = lambda order, manualCancelOrderTime="": None
        ib.status(t, "Inactive")
        assert await c.resolve_sell("sa-in-1", by="operator") is False
        ib.status(t, "Cancelled")
        assert await c.resolve_sell("sa-in-1", by="operator") is True
        assert "sa-in-1" not in c.orders.open_sell_intents()
        with pytest.raises(ValueError):
            await c.resolve_sell("sa-in-1", by="")
        await c.aclose()
    run(go())


# ======================================================== should-fixes (d), (e), (f)

def test_e_the_stage_1_ticket_is_good_only_from_open_plus_5_to_close_minus_5(tmp_path):
    s = _store(tmp_path, stage=1)
    s.fence_operator(by="operator", at=AT, approve_probe=_ticket())
    s.fence_operator(by="operator", at=AT, resubmit_off=True)
    opens, closes = entry_fence.session_hours(DAY3)

    def consume(at):     # P3: the probe sends only through consume_probe
        o = _fo("sa-probe-0000000000a1", stage=1, cost=31, qty=1, day=DAY3, account=LIVE, symbol="SPYX",
                order_type="LMT", limit=D(30), at=at, probe=True)
        return s.consume_probe(o, lane=entry_fence.PROBE_LANE, client_id=7, submitted_at=at, qty=1.0, at=at,
                               ticket_rev=s.fence_state()["ticket_rev"])
    for at in (opens + timedelta(minutes=4), closes - timedelta(minutes=4), opens, closes - timedelta(seconds=1),
               closes - timedelta(minutes=5)):                  # the last: not_after (close - 5) is exclusive
        with pytest.raises(FenceRefused, match="session|not_after"):
            consume(at)
        assert s.fence_state()["ticket"] is not None            # refused: left unconsumed
    consume(opens + timedelta(minutes=5))
    assert s.fence_state()["probe_used"]


def test_d_a_no_quote_protective_sell_goes_to_market_with_a_critical_alert():
    from stock_agent import execution as ex_mod

    eng = ex_mod.ExecutionEngine.__new__(ex_mod.ExecutionEngine)
    alerts, sent = [], []
    eng._once = set()

    async def alert(sev, title, body, key=None):
        alerts.append((sev, title))
    eng.alert = alert
    pos = SimpleNamespace(is_long=True, free_whole_qty=10, qty=10, whole_qty=10, qty_available=10, symbol="SPYX")

    async def get_position(_s):
        return pos
    eng.broker = SimpleNamespace(get_position=get_position)

    async def none(*_a, **_k):
        return []
    eng._open_orders = none

    async def own(_p):
        return 10.0
    eng._own_qty = own
    eng._caps = lambda: SimpleNamespace(fractional_shares=False)

    async def no_quote(*_a, **_k):
        raise ex_mod.ExecutionError("no quote")
    eng._quote = no_quote

    async def place(r):
        sent.append(r)
        return SimpleNamespace(filled_qty=r.qty, filled_at=AT, filled_avg_price=40.0)
    eng._place_and_wait = place
    filled, *_ = run(eng._sell_qty("SPYX", 10, "sa-x-1", reason="stop"))
    assert filled == 10 and [r.type for r in sent] == ["market"]
    assert [a[0] for a in alerts] == ["critical"] and "MARKET" in alerts[0][1]


def test_f_a_lazy_start_goes_through_the_checked_connect():
    async def go():
        ib, c = make()
        c.orders = client_mod.UnavailableOrderStore("synthetic: read-only")
        alerts = _alerts(c)
        with pytest.raises(BrokerError):
            await c.get_positions()
        assert not ib.isConnected()
        assert any(a[0] == "critical" and "orders DB unavailable" in a[1] for a in alerts)
    run(go())


# ======================================================== V1, V3, V4 (lead rulings on 112a996)

@pytest.mark.parametrize("sidecar", ["missing", "corrupt"])
def test_v1_clear_rollback_with_an_unknown_sidecar_counts_the_budget_as_exhausted(tmp_path, sidecar):
    s = _store(tmp_path, stage=2, name="orders.sqlite3")
    s.fence_debit(_fo("sa-a", cost=100), at=AT)                 # in the backup
    _backup(tmp_path)
    s.fence_debit(_fo("sa-b", cost=900), at=AT)                 # after it: lost from the DB
    s.close()
    for side in ("-wal", "-shm"):
        (tmp_path / f"orders.sqlite3{side}").unlink(missing_ok=True)
    shutil.copy(tmp_path / "backup", tmp_path / "orders.sqlite3")
    hw = tmp_path / "orders.sqlite3.hw"
    if sidecar == "missing":
        hw.unlink()
    else:
        hw.write_text("{not json")
    s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
    assert s2.fence_rollback()
    st = s2.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert D(st["cum_usd"]) == D(st["cum_cap"]) and D(st["day_usd"]) == D(st["day_cap"])
    assert st["probe_used"] is True and st["ticket"] is None and st["stage"] == 1
    assert st["day"] == AT.date().isoformat()


def test_v3_an_inactive_order_is_working_for_clear_rollback(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        _backup(tmp_path)
        await c.submit_order(_exit(qty=29, cid="sa-lost"))
        ib2, c2, _alerts2 = await _restore(tmp_path, c)
        ib2._trades.append(_trade(c2, ref="sa-lost", qty=29, status="Inactive"))
        ib2.cancelOrder = lambda order, manualCancelOrderTime="": None           # no answer
        assert await c2.connect()
        await c2.get_account()
        with pytest.raises(BrokerError, match="working order"):
            await c2.entry_stage_action(by="operator", clear_rollback=True)
        assert c2.orders.fence_rollback()
        await c2.aclose()
    run(go())


def test_v4_a_lost_fence_only_buy_is_named_a_stock_buy_intent(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        with c.orders._db:          # what clear_rollback writes for a lost fence-only debit (no orders row)
            c.orders._db.execute("INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?,?,?,?)",
                                 ("sa-lost-buy", "50", "50", AT.isoformat()))
        with pytest.raises(BrokerError, match="unresolved stock BUY intent sa-lost-buy") as e:
            await c.submit_order(req(qty=1, client_order_id="sa-new-buy"))
        assert "option intent" not in e.value.message and ib.placed == []
        await c.aclose()
    run(go())
