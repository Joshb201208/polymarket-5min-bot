"""Risk rulings (b)/(c), 3 Dec 2026: the durable write interlock and durable entry freezes.

The interlock file next to the orders DB is armed ("running") at connect before any order
write, and set "clean" only by a clean close with no failed sell-evidence write. Anything
else holds every new order, stop and replace from the next boot (own cancels still go),
until the offline operator verb clears it. Synthetic data only.
"""

from __future__ import annotations

import json

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_entry_fence import _alerts, _client, _exit
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401
from tests.test_ibkr_n_rulings import _restart


def _path(c):
    return wil.interlock_path(c.orders)


def _state(c):
    return json.loads(_path(c).read_text())["state"]


def test_armed_before_writes_and_clean_only_on_a_clean_close(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        assert _state(c) == wil.RUNNING                       # armed at connect, before any order
        c2 = await _restart(tmp_path, c, ib)                  # clean close -> clean -> re-armed
        assert _state(c2) == wil.RUNNING and c2._interlock_hold is None
        await c2.submit_order(_exit(29, "sa-exit-0001"))
        assert len(ib.placed) == 1
        await c2.aclose()
        assert _state(c2) == wil.CLEAN
        c2.orders.close()
    run(go())


def test_a_crash_holds_every_new_order_on_the_next_boot_but_not_cancels(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-exit-0001"))
        c.aclose = c.session.aclose                           # a crash: no clean close
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert c2._interlock_hold and "did not close cleanly" in c2._interlock_hold
            seen = _alerts(c2)
            c2.session._marker_alerted.discard("write-interlock")   # a new process pages again
            c2._arm_interlock()
            assert any(lvl == "critical" and "write interlock" in title for lvl, title, _b in seen)
            with pytest.raises(BrokerError, match="write interlock"):
                await c2.submit_order(_exit(29, "sa-exit-0002"))
            assert len(ib.placed) == 1
            c2._order_gate("cancel")                         # own exact cancels still go
            with pytest.raises(BrokerError, match="write interlock"):
                c2._order_gate("replace")
        finally:
            await c2.aclose()
            assert _state(c2) == wil.RUNNING                  # a held process never sets clean
            c2.orders.close()
    run(go())


def test_a_sell_evidence_write_failure_writes_fault_and_a_failed_fault_write_still_holds(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.submit_order(_exit(29, "sa-exit-0001"))
        t = ib._trades[-1]

        def no_wal(ev):
            raise OSError(28, "No space left on device")
        real_wal, real_write = c.orders._latch_wal_write, wil.write_state
        c.orders._latch_wal_write = no_wal
        wil.write_state = lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        try:
            ib.status(t, "Cancelled", filled=0)
        finally:
            c.orders._latch_wal_write, wil.write_state = real_wal, real_write
        assert c._interlock_hold and _state(c) == wil.RUNNING  # the fault write failed: still armed
        with pytest.raises(BrokerError, match="write interlock"):
            await c.submit_order(_exit(1, "sa-exit-0002"))     # in-process hold
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert c2._interlock_hold                          # the next boot holds too
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


@pytest.mark.parametrize("damage", ["missing", "garbage", "unknown"])
def test_a_missing_or_unreadable_interlock_with_history_holds(tmp_path, damage):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.aclose()
        p = _path(c)
        if damage == "missing":
            p.unlink()
        elif damage == "garbage":
            p.write_text("{not json")
        else:
            p.write_text(json.dumps({"state": "ok"}))
        c.aclose = lambda: c.session.aclose()
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert c2._interlock_hold
            with pytest.raises(BrokerError, match="write interlock"):
                await c2.submit_order(_exit(29, "sa-exit-0001"))
            assert ib.placed == []
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_only_the_operator_verb_clears_the_interlock(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        c.aclose = c.session.aclose
        c2 = await _restart(tmp_path, c, ib)
        assert c2._interlock_hold
        await c2.aclose()
        c2.aclose = c2.session.aclose
        c3 = await _restart(tmp_path, c2, ib)                  # a second restart: still held
        assert c3._interlock_hold
        with pytest.raises(BrokerError, match="non-empty --proof"):
            c3.clear_write_interlock(by="operator", proof=" ")
        got = c3.clear_write_interlock(by="operator", proof="reconciled with IBKR (test)")
        assert got["write_interlock"] == wil.CLEAN and got["prior"] == wil.RUNNING
        body = json.loads(_path(c3).read_text())
        assert body["by"] == "operator" and "reconciled" in body["proof"]
        await c3.aclose()
        c4 = await _restart(tmp_path, c3, ib)
        try:
            assert c4._interlock_hold is None
            await c4.submit_order(_exit(29, "sa-exit-0001"))
            assert len(ib.placed) == 1
        finally:
            await c4.aclose()
            c4.orders.close()
    run(go())


def test_an_entry_freeze_survives_restarts_until_the_operator_clears_it(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        c.freeze_entries("probe_stop", "probe filled without a verified stop (test)")
        c2 = await _restart(tmp_path, c, ib)
        assert "probe_stop" in c2.session.entry_blocks
        c3 = await _restart(tmp_path, c2, ib)
        assert "probe_stop" in c3.session.entry_blocks
        assert c3.clear_entry_freeze(by="operator", proof="stop placed by hand (test)") == {"cleared": ["probe_stop"]}
        c4 = await _restart(tmp_path, c3, ib)
        try:
            assert "probe_stop" not in c4.session.entry_blocks
        finally:
            await c4.aclose()
            c4.orders.close()
    run(go())


def test_an_unsaved_entry_freeze_holds_this_process_and_arms_the_interlock(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        real = wil.write_freezes
        wil.write_freezes = lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        try:
            c.freeze_entries("probe_stop", "probe filled without a verified stop (test)")
        finally:
            wil.write_freezes = real
        assert {"probe_stop", "entry_freeze_unsaved"} <= set(c.session.entry_blocks)
        assert _state(c) == wil.FAULT
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert c2._interlock_hold
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_an_unreadable_freeze_file_freezes_entries(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=29)
        await c.aclose()
        wil.freeze_path(c.orders).write_text("[1, 2]")
        c.aclose = lambda: c.session.aclose()
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert "entry_freeze_unreadable" in c2.session.entry_blocks
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())

