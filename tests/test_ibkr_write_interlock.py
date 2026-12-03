"""Risk rulings (b)/(c), 3 Dec 2026: the durable write interlock and durable entry freezes.

The interlock file next to the orders DB is armed ("running") at connect before any order
write, and set "clean" only by a clean close with no failed sell-evidence write. Anything
else holds every new order, stop and replace from the next boot (own cancels still go),
until the offline operator verb clears it. Synthetic data only.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_entry_fence import _alerts, _client, _exit
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401
from tests.test_ibkr_n_rulings import _restart


def dress_text(at, *, counts=(0, 0, 0), result="RESULT PASS", gen=1):
    """A synthetic read-only dress-rehearsal output (scripts/ibkr_dress_rehearsal.py lines)."""
    pos, opn, exe = counts
    rows = [{"check": "started", "ok": True, "at": at.isoformat()},
            {"check": "connect", "ok": True, "generation": gen, "ready": True},
            {"check": "positions", "ok": True, "count": pos, "adapter_count": pos},
            {"check": "open_orders", "ok": True, "count": opn, "adapter_count": opn},
            {"check": "executions", "ok": True, "today": exe, "journal": exe, "unjournaled": 0},
            {"check": "reconcile", "ok": True, "generation": gen, "reconciled": gen}]
    return "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n" + result + "\n"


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
        for bad in (" ", "ok", "x" * 19):
            with pytest.raises(BrokerError, match="non-empty --proof"):
                c3.clear_write_interlock(by="operator", proof=bad, dress=dress_text(ib.now))
        with pytest.raises(BrokerError, match="dress-output is required"):
            c3.clear_write_interlock(by="operator", proof="reconciled with IBKR (test)")
        assert c3._interlock_hold                              # a refused clear changes nothing
        got = c3.clear_write_interlock(by="operator", proof="reconciled with IBKR (test)",
                                       dress=dress_text(ib.now - timedelta(minutes=5), counts=(1, 1, 2)), now=ib.now)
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
        assert c3.clear_entry_freeze(by="operator", proof="stop placed by hand at IBKR (test)") == {"cleared": ["probe_stop"]}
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



# ================================================================ lead (1): which stops are clean

_CHILD = r'''
import asyncio, dataclasses, os, signal, sys
sys.path.insert(0, os.getcwd())
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.test_ibkr_equity import make, write_marker
import tests.test_ibkr_equity as eq

from pathlib import Path
eq._MARKER["path"] = write_marker(Path(sys.argv[3]))

async def main():
    ib, c = make()
    c.orders = SqliteOrderStore(sys.argv[1])
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)        # as stock_agent.__main__
    assert await c.connect()

    async def slow_close():                                  # a socket close slower than 1 s
        await asyncio.sleep(5)
    c.session.aclose = slow_close
    print("armed", flush=True)
    await stop.wait()
    try:
        async with asyncio.timeout(1):                       # as the scheduler's cleanup
            await c.aclose()
    except TimeoutError:
        pass
    print("closed", flush=True)

asyncio.run(main())
'''


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGKILL"])
def test_a_real_sigterm_stop_is_clean_and_a_sigkill_holds(tmp_path, sig):
    import signal
    import subprocess
    import sys
    from pathlib import Path

    db = tmp_path / "orders.sqlite3"
    (tmp_path / "m").mkdir()
    child = subprocess.Popen([sys.executable, "-c", _CHILD, str(db), sig, str(tmp_path / "m")], cwd=str(Path(__file__).resolve().parent.parent),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "armed", child.stderr.read()
        p = Path(str(db) + ".write-interlock")
        assert json.loads(p.read_text())["state"] == wil.RUNNING
        child.send_signal(getattr(signal, sig))
        child.wait(timeout=20)
    finally:
        if child.poll() is None:
            child.kill()
    state = json.loads(p.read_text())["state"]
    if sig == "SIGTERM":
        assert child.returncode == 0 and state == wil.CLEAN       # routine stop/restart/deploy
    else:
        assert child.returncode == -signal.SIGKILL and state == wil.RUNNING   # kill/OOM/power loss: held
        assert wil.read_state(p)[1] and "did not close cleanly" in wil.read_state(p)[1]


# ================================================================ lead ruling: the dress-bound clear

NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)                  # 10:00 NY


@pytest.mark.parametrize("bad,why", [
    (dress_text(NOW, result="RESULT FAIL"), "RESULT PASS"),
    (dress_text(NOW - timedelta(hours=13)), "not from today"),
    (dress_text(NOW + timedelta(seconds=5)), "not from today"),
    (dress_text(datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)), "not from today"),
    (dress_text(NOW, gen=0), "reconciled generation"),
    (dress_text(NOW).replace('"check": "started", ', '"check": "begun", '), "no started time"),
    (dress_text(NOW).replace('"check": "positions", "count": 0, "ok": true', '"check": "positions", "count": 0, "ok": false'),
     "positive answers"),
    (dress_text(NOW, counts=(0, 1, 0)), "zero open orders"),
    (dress_text(NOW, counts=(1, 0, 0)), "zero open orders"),
    (dress_text(NOW, counts=(0, 0, 1)), "zero open orders"),
])
def test_a_bootstrap_clear_binds_a_flat_dress_rehearsal_of_today(bad, why):
    with pytest.raises(ValueError, match=why):
        wil.check_dress(bad, NOW, bootstrap=True)
    got = wil.check_dress(dress_text(NOW - timedelta(hours=1)), NOW, bootstrap=True)
    import hashlib
    assert got["sha256"] == hashlib.sha256(dress_text(NOW - timedelta(hours=1)).encode()).hexdigest()
    assert got["open_orders"] == got["positions"] == got["executions_today"] == 0 and got["generation"] == 1
    assert wil.check_dress(dress_text(NOW, counts=(1, 1, 3)), NOW, bootstrap=False)["executions_today"] == 3


def test_a_held_interlock_refuses_prepare_probe_but_not_offline_stage_actions(tmp_path):
    """Lead: approve-probe / declare-resubmit-off are offline state changes and still work
    while held; prepare_probe (the only probe send path) refuses."""
    from tests.test_ibkr_entry_fence import _ticket
    from tests.test_ibkr_probe_send import _quote

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        c.aclose = c.session.aclose
        c2 = await _restart(tmp_path, c, ib, stage=1)
        try:
            assert c2._interlock_hold
            await c2.entry_stage_action(by="operator", approve_probe=_ticket(ib))
            await c2.entry_stage_action(by="operator", resubmit_off=True)
            got = await c2.prepare_probe(quote=_quote(ib))
            assert got["req"] is None and "write interlock held" in got["reason"] and ib.placed == []
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())
