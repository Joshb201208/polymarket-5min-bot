"""Commit C: the one typed durable end state at a graceful close (retire_on_shutdown), the
typed process exit code, and the shutdown page. Table-driven against the outcome table in
``IbkrClient._retire`` (Risk C6, lead/Risk C9 final). Synthetic fixtures only; real files,
real write-interlock CAS / fsync / flock, real fence and real incident delivery.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_agent.ibkr import client as cl
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_bootstrap_interlock import dress  # noqa: F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker, make, run  # noqa: F401

WT = Path(__file__).resolve().parents[1]
PAGE_KEY = "retire-held-write-failed"
PAGE_TITLE = "IBKR: durable HOLD not saved at shutdown"
CLEAN_UNCONFIRMED_LOG = "IBKR write interlock: clean on close not confirmed by its read-back"


def _pythonpath():
    """This worktree first, then the running interpreter's own extra path (3.14 env)."""
    return os.pathsep.join(p for p in (str(WT), os.environ.get("PYTHONPATH", "")) if p)


def _path(c):
    return wil.interlock_path(c.orders)


def _rec(c):
    return wil.read_record(_path(c))[0]


async def _armed_client(tmp_path):
    from tests.test_ibkr_entry_fence import _client
    ib, c = await _client(tmp_path, stage=2, lot=0)
    assert _rec(c)["state"] == wil.RUNNING and c._interlock_armed
    return ib, c


def _says(c):
    out = []
    c.session._say = lambda level, title, body, key=None: out.append((level, title, body, key))
    return out


def _body(cause):
    """The exact closed page body (Security C8 (iv)): fixed text + ONE closed cause."""
    return (f"The bot stopped but could not confirm its durable HOLD record ({cl._RETIRE_CAUSES[cause]}). "
            f"{cl.LATCH_UNVERIFIED_TEXT} Do not restart the bot until the record is checked.")


def _exit_code(c):
    from stock_agent import __main__ as entrypoint
    return entrypoint._shutdown_exit_code(SimpleNamespace(broker=c))


def _eio_interlock_temp(monkeypatch):
    """A real failing fsync at the OS boundary (EIO) only for the write interlock's temp
    file (wil._write's fsync before the rename); every other fsync (the orders DB) is real."""
    real = os.fsync

    def fsync(fd):
        try:
            name = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            name = ""
        if ".write-interlock.tmp-" in os.path.basename(name):
            raise OSError(5, "Input/output error (test)")
        return real(fd)
    monkeypatch.setattr(os, "fsync", fsync)


def _eio(monkeypatch, *, dirs_only=False):
    """A real failing fsync at the OS boundary (EIO): every fd, or only directory fds (the
    fsync after wil._write's os.replace)."""
    real = os.fsync

    def fsync(fd):
        if not dirs_only or stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error (test)")
        return real(fd)
    monkeypatch.setattr(os, "fsync", fsync)


class _Contended:
    """The write mutex really held by ANOTHER process (spawn) until released."""

    def __init__(self, path):
        import multiprocessing

        from tests.test_ibkr_b2_sink import _hold_mutex
        ctx = multiprocessing.get_context("spawn")
        ready, self.release = ctx.Event(), ctx.Event()
        self.proc = ctx.Process(target=_hold_mutex, args=(path, ready, self.release))
        self.proc.start()
        assert ready.wait(20)

    def done(self):
        self.release.set()
        self.proc.join(20)


def _unverified_latch(c):
    """The REAL all-writes latch whose durable write loses a really contended flock; no
    background re-attempt (B4-1); then the mutex is free again."""
    c.LATCH_RETRY_S = 60.0
    hold = _Contended(_path(c))
    try:
        c.hold_all_writes("synthetic proof failure")
        if c._latch_retry_task is not None:
            c._latch_retry_task.cancel()
    finally:
        hold.done()
    assert c._latch_durable is False and c.durable_hold_verified() is False


# ------------------------------------------------------------------ row set-ups (state at close)

def _row_routine(c, mp):
    pass


def _row_routine_clean_readback_mismatch(c, mp):
    real_cas, real_read, wrote = wil.cas, wil.read_record, {}

    def cas(*a, **k):
        out = real_cas(*a, **k)
        wrote["x"] = True
        return out

    def read_record(p, *a, **k):                       # the read-back after the CLEAN CAS differs
        rec, why = real_read(p, *a, **k)
        return ({**rec, "nonce": "0" * 32}, why) if wrote and rec else (rec, why)
    mp.setattr(wil, "cas", cas)
    mp.setattr(wil, "read_record", read_record)


def _row_ordinary_hold(c, mp):
    c._interlock_hold = "a test hold of 0000 shares"


def _row_hold_temp_fsync_eio(c, mp):
    _row_ordinary_hold(c, mp)
    _eio(mp)


def _row_hold_dir_fsync_eio_after_rename(c, mp):
    _row_ordinary_hold(c, mp)
    _eio(mp, dirs_only=True)


def _row_hold_failed_cas(c, mp):
    _row_ordinary_hold(c, mp)
    mp.setattr(wil, "MUTEX_BOT_S", 0.05)
    c.__dict__["_t_contend"] = _Contended(_path(c))      # still held while close runs


def _row_hold_failed_readback(c, mp):
    _row_ordinary_hold(c, mp)
    real_cas, real_read, wrote = wil.cas, wil.read_record, {}

    def cas(*a, **k):
        out = real_cas(*a, **k)
        wrote["x"] = True
        return out

    def read_record(p, *a, **k):                       # the read-back after the CAS differs
        rec, why = real_read(p, *a, **k)
        return ({**rec, "nonce": "0" * 32}, why) if wrote and rec else (rec, why)
    mp.setattr(wil, "cas", cas)
    mp.setattr(wil, "read_record", read_record)


def _row_hold_missing(c, mp):
    _row_ordinary_hold(c, mp)
    _path(c).unlink()


def _row_hold_corrupt(c, mp):
    _row_ordinary_hold(c, mp)
    _path(c).write_bytes(b'{"state": "running", "nonce": ')


def _row_hold_unreadable(c, mp):
    _row_ordinary_hold(c, mp)
    _path(c).chmod(0)


def _foreign(c):
    """Another writer's RUNNING record (a real CAS rotates the nonce)."""
    cur = _rec(c)
    wil.cas(_path(c), cur["nonce"], wil.RUNNING, expect=wil.RUNNING)


def _row_hold_foreign(c, mp):
    _row_ordinary_hold(c, mp)
    _foreign(c)


def _row_armed_foreign(c, mp):
    _foreign(c)


def _row_boot_unsaved(c, mp):
    c._hold_unsaved = True        # set by production where an admission hold write failed


def _row_fault_write_failed(c, mp):
    """The REAL FAULT write fails (EIO at wil._write's temp fsync): the file still says this
    process's RUNNING; close must not retire it as an ordinary HELD (that would weaken the
    FAULT's restart fence: an ordinary HELD admits an own cancel, a foreign RUNNING does not)."""
    _eio(mp)
    c._interlock_fault("sell evidence write failed (synthetic)")
    mp.undo()
    assert _rec(c)["state"] == wil.RUNNING and c._interlock_hold


def _row_latch_unverified(c, mp):
    _unverified_latch(c)


def _row_sell_latch_failed(c, mp):
    def boom(**kw):
        raise OSError(5, "Input/output error (test)")
    mp.setattr(c.orders, "latch_sell_cum", boom)
    assert c._latch(ref="sa-0000000000000001") is None and c._latch_failed is True
    mp.undo()


def _row_latch_looks_held(c, mp):
    """The latch's os.replace landed (the file now LOOKS held, all_writes) but its directory
    fsync failed: never confirmed. Close must not treat how the file looks as evidence."""
    c.LATCH_RETRY_S = 60.0
    _eio(mp, dirs_only=True)
    c.hold_all_writes("synthetic proof failure")
    if c._latch_retry_task is not None:
        c._latch_retry_task.cancel()
    mp.undo()
    assert c._latch_durable is False and wil.all_writes_held(_rec(c)) and _rec(c)["state"] == wil.HELD


def _never_hold_all_writes(mp):
    def refuse(*a, **k):
        raise AssertionError("close called wil.hold_all_writes")
    mp.setattr(wil, "hold_all_writes", refuse)


def _row_latch_saved_by_another_writer(c, mp):
    """Risk R7: an operator's all-writes hold in this process's own epoch, saved BEFORE the
    bot's latch. The latch receipt is as today (a same-epoch hold found: verified), but this
    process's CAS wrote nothing, so it is never cached as its own: close writes nothing, 75.
    The known epoch as B4's tests carry it (a real CAS), read by the real fence."""
    path, r0 = _path(c), _rec(c)
    r1 = wil.cas(path, r0["nonce"], r0["state"], expect=r0["state"], epoch_id="0000000000000001")
    c._interlock_nonce = r1["nonce"]
    assert c._fence_why(own_cancel=False) == (None, False) and c._fence_rec["epoch_id"] == "0000000000000001"
    wil.hold_all_writes(path, by="operator", reason="synthetic operator hold 0000")
    c.hold_all_writes("synthetic proof failure")
    assert c._latch_durable is True and c._own_hold_rec is None and wil.all_writes_held(_rec(c))
    _never_hold_all_writes(mp)


def _row_latch_durable_held(c, mp):
    c.hold_all_writes("synthetic proof failure")
    assert c._latch_durable is True and _rec(c)["state"] == wil.HELD
    c.__dict__["_t_aw_before"] = _rec(c)
    _never_hold_all_writes(mp)


def _row_latch_durable_fault(c, mp):
    c._interlock_fault("sell evidence write failed (synthetic)")
    assert _rec(c)["state"] == wil.FAULT
    c.hold_all_writes("synthetic proof failure")
    assert c._latch_durable is True and _rec(c)["state"] == wil.FAULT and wil.all_writes_held(_rec(c))
    c.__dict__["_t_aw_before"] = _rec(c)
    _never_hold_all_writes(mp)


def _row_latch_durable_then_changed(c, mp):
    c.hold_all_writes("synthetic proof failure")
    assert c._latch_durable is True
    cur = _rec(c)
    wil.cas(_path(c), cur["nonce"], wil.HELD, expect=wil.HELD, why="another writer (synthetic)")


# expect: (outcome, cause, disk) with disk one of
#   "unchanged" (the exact bytes before close), "missing", a dict of required record fields
ROWS = [
    ("routine_clean", _row_routine, "clean", None, {"state": wil.CLEAN}),
    ("routine_clean_readback_mismatch", _row_routine_clean_readback_mismatch, "clean_write_failed", None,
     {"state": wil.CLEAN}),
    ("ordinary_hold_plain_held", _row_ordinary_hold, "held", None,
     {"state": wil.HELD, "retired": True, "all_writes": None, "post_probe": None, "operator_hold": None,
      "held_from": None}),
    ("hold_temp_fsync_eio", _row_hold_temp_fsync_eio, "held_write_failed", "write", "unchanged"),
    ("hold_dir_fsync_eio_after_rename", _row_hold_dir_fsync_eio_after_rename, "held_write_failed",
     "write", {"state": wil.HELD, "retired": True}),
    ("hold_failed_cas", _row_hold_failed_cas, "held_write_failed", "write", "unchanged"),
    ("hold_failed_readback", _row_hold_failed_readback, "held_write_failed", "write",
     {"state": wil.HELD}),
    ("hold_missing_file", _row_hold_missing, "held_write_failed", "no_evidence", "missing"),
    ("hold_corrupt_file", _row_hold_corrupt, "held_write_failed", "no_evidence", "unchanged"),
    ("hold_unreadable_file", _row_hold_unreadable, "held_write_failed", "no_evidence", "unchanged"),
    ("hold_foreign_file", _row_hold_foreign, "held_write_failed", "no_evidence", "unchanged"),
    ("armed_nothing_owed_foreign", _row_armed_foreign, "held_write_failed", "no_evidence",
     "unchanged"),
    ("boot_hold_unsaved", _row_boot_unsaved, "held_write_failed", "hold_unsaved", "unchanged"),
    ("fault_write_failed", _row_fault_write_failed, "held_write_failed", "hold_unsaved", "unchanged"),
    ("latch_unverified_mutex_free", _row_latch_unverified, "held_write_failed", "all_writes_unsaved",
     "unchanged"),
    ("sell_latch_failed", _row_sell_latch_failed, "held_write_failed", "sell_evidence_unsaved", "unchanged"),
    ("latch_looks_held_after_unconfirmed_replace", _row_latch_looks_held, "held_write_failed",
     "all_writes_unsaved", "unchanged"),
    ("latch_saved_by_another_writer", _row_latch_saved_by_another_writer, "held_write_failed",
     "all_writes_unsaved", "unchanged"),
    ("latch_durable_own_held", _row_latch_durable_held, "held", None,
     {"state": wil.HELD, "retired": True, "all_writes": True}),
    ("latch_durable_own_fault", _row_latch_durable_fault, "held", None,
     {"state": wil.FAULT, "retired": True, "all_writes": True}),
    ("latch_durable_then_changed", _row_latch_durable_then_changed, "held_write_failed",
     "all_writes_unsaved", "unchanged"),
]


@pytest.mark.parametrize("name,setup,outcome,cause,disk", ROWS, ids=[r[0] for r in ROWS])
def test_c_table_the_retire_outcome_table(tmp_path, monkeypatch, caplog, name, setup, outcome, cause, disk):
    """One row of ``_retire``'s table each: state at close -> disk action -> outcome -> exit."""
    async def go():
        _ib, c = await _armed_client(tmp_path)
        path = _path(c)
        said = _says(c)
        setup(c, monkeypatch)
        before = path.read_bytes() if path.exists() and os.access(path, os.R_OK) else None
        if name == "hold_unreadable_file":
            path.chmod(0o600)
            before = path.read_bytes()
            path.chmod(0)
        try:
            await c.aclose()
        finally:
            monkeypatch.undo()
            contend = c.__dict__.get("_t_contend")
            if contend is not None:
                contend.done()
            if path.exists():
                path.chmod(0o600)
        assert c.shutdown_outcome == outcome, (c.shutdown_outcome, said)
        assert c.retire_on_shutdown() == outcome                      # decided once
        assert _exit_code(c) == (75 if outcome == cl.SHUTDOWN_HELD_WRITE_FAILED else None)
        pages = [(lv, t, b) for lv, t, b, k in said if k == PAGE_KEY]
        if outcome == cl.SHUTDOWN_HELD_WRITE_FAILED:
            assert len(pages) == 1 and pages[0][0] == "critical" and pages[0][1] == PAGE_TITLE, said
            assert pages[0][2] in {_body(k) for k in cl._RETIRE_CAUSES}, pages      # closed text only
            if cause is not None:
                assert pages[0][2] == _body(cause), pages
        else:
            assert pages == [], said
        assert not any("verified" in t for _lv, t, _b, _k in said), said          # no receipt from close
        durable = name.startswith("latch_durable") or name == "latch_saved_by_another_writer"
        assert c._latch_durable is durable                             # close never sets or upgrades it
        if disk == "unchanged":
            assert path.read_bytes() == before
        elif disk == "missing":
            assert not path.exists()
        else:
            rec = _rec(c)
            for k, v in disk.items():
                assert rec.get(k) == v, (k, rec)
        if name.startswith("latch_durable_own"):                       # carried, never re-written by close
            was = c.__dict__["_t_aw_before"]
            assert {k: _rec(c).get(k) for k in ("operator_hold", "held_from", "epoch_id")} == \
                   {k: was.get(k) for k in ("operator_hold", "held_from", "epoch_id")}
            # Risk R2: the provenance BYTES are kept; a FAULT also keeps its own why
            for k in ("operator_hold", "held_from"):
                assert was.get(k) and json.dumps(_rec(c)[k], sort_keys=True) == json.dumps(was[k], sort_keys=True), k
            if name == "latch_durable_own_fault":
                assert _rec(c)["why"] == was["why"], (_rec(c)["why"], was["why"])
                assert "sell evidence" in was["held_from"]["why"], was["held_from"]
        if name == "ordinary_hold_plain_held":
            assert "ordinary in-process hold" in _rec(c)["why"]
        unconfirmed = [r for r in caplog.records if r.levelno == logging.ERROR
                       and r.getMessage() == CLEAN_UNCONFIRMED_LOG]
        assert len(unconfirmed) == (1 if name == "routine_clean_readback_mismatch" else 0), caplog.text
    caplog.set_level(logging.ERROR, logger=cl.logger.name)
    run(go())


def test_c_table_the_typed_names_are_pinned():
    assert (cl.SHUTDOWN_HELD_WRITE_FAILED, cl.SHUTDOWN_HELD, cl.SHUTDOWN_CLEAN) == ("held_write_failed", "held", "clean")
    assert (cl._CAUSE_TIMEOUT, cl._CAUSE_WRITE, cl._CAUSE_NO_EVIDENCE, cl._CAUSE_HOLD_UNSAVED, cl._CAUSE_AW_UNSAVED) == \
        ("timeout", "write", "no_evidence", "hold_unsaved", "all_writes_unsaved")
    assert cl._CAUSE_SELL_UNSAVED == "sell_evidence_unsaved"
    assert set(cl._RETIRE_CAUSES) == {"timeout", "write", "no_evidence", "hold_unsaved", "all_writes_unsaved",
                                      "sell_evidence_unsaved"}
    assert cl._RETIRE_CAUSES["all_writes_unsaved"] == \
        "the all-writes hold could not be confirmed as this process's own saved record"
    assert cl._RETIRE_CAUSES["no_evidence"] == "it could not be confirmed as this process's own record"
    assert cl._RETIRE_CAUSES["sell_evidence_unsaved"] == "a sell-evidence record was never saved"


def test_c_table_the_docstring_carries_every_row():
    doc = cl.IbkrClient._retire.__doc__
    for frag in ("outer bound expired", "start proof in flight", "never saved", "file != own all-writes",
                 "own HELD a-w hold", "own FAULT a-w", "missing / corrupt / unreadable", "probe handed",
                 "saved by another", "never armed included", "transport-failure HELD", "W8, no a-w latch, any process",
                 "its why kept",
                 "ordinary in-process hold only", "fsync / read-back fails", "nothing owed, not own RUNNING",
                 "CAS -> CLEAN", "clean_write_failed", "bootstrap_burned", "candidate changed"):
        assert frag in doc, frag
    assert "Close NEVER calls wil.hold_all_writes" in " ".join(doc.split())


# ------------------------------------------------------------------ the post-probe rows

def test_c_2_a_close_after_the_probe_is_held_and_typed(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        _ib, c = await _filled_probe(tmp_path)
        await _stop(c)
        await c.aclose()
        rec = _rec(c)
        assert rec["state"] == wil.HELD and rec.get("post_probe") and rec.get("retired") is True
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
    run(go())


def test_c_9_post_probe_with_an_unverified_latch_writes_nothing_and_is_75(tmp_path):
    """Risk C9 precision 1: the all-writes-receipt row covers the post-probe case: no write,
    no upgrade, 75 (supersedes the earlier Q6 allowance)."""
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        said = _says(c)
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        release.set()
        proc.join(20)
        assert c._probe_sent and c._latch_durable is False
        before = path.read_bytes()
        await c.aclose()
        seen.update(same=path.read_bytes() == before, outcome=c.shutdown_outcome,
                    pages=[b for _l, _t, b, k in said if k == PAGE_KEY])
    _contended_latch(tmp_path, body)
    assert seen["same"] and seen["outcome"] == cl.SHUTDOWN_HELD_WRITE_FAILED, seen
    assert seen["pages"] == [_body(cl._CAUSE_AW_UNSAVED)], seen


# ------------------------------------------------------------------ C9: the restart fence after close

async def _fresh(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    ib, c = make()
    ib.positions = []
    c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    return ib, c


@pytest.mark.parametrize("row,arm_refused,cancel", [
    ("latch_unverified", True, "refused"),             # C9 (ii): left own RUNNING = foreign to a new process
    ("ordinary_hold", True, "exempt"),                 # C9 (iii): ordinary HELD keeps the own-cancel exemption
    ("latch_durable", True, "refused_latch"),          # C9 (iv): all_writes carried: refused
])
def test_c_9_a_fresh_process_on_the_file_close_left(tmp_path, monkeypatch, row, arm_refused, cancel):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        _says(c)
        {"latch_unverified": _row_latch_unverified, "ordinary_hold": _row_ordinary_hold,
         "latch_durable": _row_latch_durable_held}[row](c, monkeypatch)
        await c.aclose()
        monkeypatch.undo()
        c.orders.close()
        _ib2, c2 = await _fresh(tmp_path)
        try:
            why, latch = c2._fence_why(own_cancel=True)
            if cancel == "exempt":
                assert (why, latch) == (None, False)
            elif cancel == "refused_latch":
                assert why and latch is True
            else:
                assert why and "own cancel refused" in why and latch is False
            _says(c2)
            await c2.connect()
            assert c2._interlock_armed is False
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


# ------------------------------------------------------------------ C2: the burn, exact vs changed

def test_c_2_a_changed_pre_proof_candidate_is_not_burned(tmp_path, dress):
    from datetime import datetime, timezone

    from stock_agent.ibkr.orders_store import SqliteOrderStore
    from tests.test_ibkr_bootstrap_interlock import DB, _epoch

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        ib.fail_connect = 99
        c.orders = SqliteOrderStore(data / DB)
        _says(c)
        assert not await c.connect()
        cur = wil.read_record(path)[0]
        assert cur["state"] == wil.CLEARED
        wil.cas(path, cur["nonce"], wil.CLEARED, expect=wil.CLEARED)       # another writer: changed
        before = path.read_bytes()
        await c.aclose()
        c.orders.close()
        assert path.read_bytes() == before and c.shutdown_outcome == cl.SHUTDOWN_UNCHANGED
    run(go())


# ------------------------------------------------------------------ never-armed rows (Risk R5b/c, R6)

def _na_burn(c, mp):
    pass                                   # control: no latch, exact CLEARED candidate -> burned


def _na_latch_cleared(c, mp):
    """R5b/c: an unverified all-writes latch in a NEVER-armed process over an exact CLEARED
    candidate: no burn, no write, 75."""
    _unverified_latch(c)
    assert c._bootstrap_pending is not None and c._all_writes_latch is not None


def _na_latch_proof_in_flight(c, mp):
    """R5b: the REAL proof tripwire wrote the in-progress record (proof in flight), then an
    unverified latch: no _hold_after_dispatch write over it, 75."""
    c._proof_tripwire()
    assert c._proof_begun and _rec(c).get("proof_started")
    _unverified_latch(c)


def _na_w8(c, mp):
    """R8: the REAL W8 sell-evidence latch write fails (OSError at the orders store) in a
    never-armed process."""
    _row_sell_latch_failed(c, mp)
    assert c._all_writes_latch is None


def _na_w8_proof_in_flight(c, mp):
    """R8: proof in flight (the real tripwire), then W8: the stamped proof record is not
    touched (no _hold_after_dispatch write), 75."""
    c._proof_tripwire()
    assert c._proof_begun and _rec(c).get("proof_started")
    _na_w8(c, mp)


def _na_hold_unsaved_proof_in_flight(c, mp):
    """R8: proof in flight, then a hold this process needed was never saved (as production
    sets it): the stamped proof record is not touched, 75."""
    c._proof_tripwire()
    assert c._proof_begun
    c._hold_unsaved = True


NA_ROWS = [
    ("na_cleared_candidate_burned", _na_burn, None, "held", None),
    ("na_latch_over_cleared_candidate", _na_latch_cleared, None, "held_write_failed", "all_writes_unsaved"),
    ("na_latch_over_proof_in_flight", _na_latch_proof_in_flight, None, "held_write_failed", "all_writes_unsaved"),
    ("na_w8_over_cleared_candidate", _na_w8, None, "held_write_failed", "sell_evidence_unsaved"),
    ("na_w8_over_proof_in_flight", _na_w8_proof_in_flight, None, "held_write_failed", "sell_evidence_unsaved"),
    ("na_hold_unsaved_over_proof_in_flight", _na_hold_unsaved_proof_in_flight, None, "held_write_failed",
     "hold_unsaved"),
    # R6: a non-transport connect failure; its HELD CAS fails before the rename (EIO, temp fsync)
    ("na_transport_failure_held_cas_eio", None, ValueError, "held_write_failed", "hold_unsaved"),
]


@pytest.mark.parametrize("name,setup,connect_exc,outcome,cause", NA_ROWS, ids=[r[0] for r in NA_ROWS])
def test_c_table_never_armed_rows(tmp_path, dress, monkeypatch, name, setup, connect_exc, outcome, cause):
    from datetime import datetime, timezone

    from stock_agent.ibkr.orders_store import SqliteOrderStore
    from tests.test_ibkr_bootstrap_interlock import DB, _epoch

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        c.orders = SqliteOrderStore(data / DB)
        said = _says(c)
        if connect_exc is None:
            ib.fail_connect = 99                                       # transport-only: candidate kept
        else:
            async def connect(*a, **k):
                raise connect_exc("synthetic SDK error (not transport-only)")
            ib.connectAsync = connect
            _eio_interlock_temp(monkeypatch)
        cleared = path.read_bytes()
        assert not await c.connect()
        monkeypatch.undo()
        assert c._interlock_armed is False and not c.__dict__.get("_armed_once")
        if setup is not None:
            setup(c, monkeypatch)
        before = path.read_bytes()
        await c.aclose()
        monkeypatch.undo()
        c.orders.close()
        assert c.shutdown_outcome == outcome, (c.shutdown_outcome, said)
        assert _exit_code(c) == (75 if outcome == cl.SHUTDOWN_HELD_WRITE_FAILED else None)
        pages = [b for _l, _t, b, k in said if k == PAGE_KEY]
        if cause is None:
            assert pages == [] and wil.read_record(path)[0].get("bootstrap_burned") is True
            return
        assert pages == [_body(cause)], said
        assert path.read_bytes() == before                             # no write at all
        if name in ("na_latch_over_cleared_candidate", "na_w8_over_cleared_candidate"):
            assert before == cleared and wil.read_record(path)[0]["state"] == wil.CLEARED   # exact CLEARED bytes
            ib2, c2 = make()                                           # a fresh process on that file
            c2.orders = SqliteOrderStore(data / DB)
            try:
                why, latch = c2._fence_why(own_cancel=True)
                assert why and "own cancel refused" in why and latch is False, (why, latch)
            finally:
                c2.orders.close()
        if name == "na_transport_failure_held_cas_eio":
            assert before == cleared                                   # the HELD CAS never landed
        if "proof_in_flight" in name:
            assert wil.read_record(path)[0].get("proof_started")      # the stamped proof record, as it was
    run(go())


def test_c_table_never_armed_no_candidate_w8(tmp_path, monkeypatch):
    """R8 (the never-armed, no-candidate row): W8 in a process that never armed and read no
    candidate: 75, sell_evidence_unsaved, nothing written anywhere in the data dir."""
    async def go():
        _ib, c = await _fresh(tmp_path)
        said = _says(c)
        assert c._bootstrap_pending is None and not c.__dict__.get("_armed_once")
        _na_w8(c, monkeypatch)
        db = {"orders.sqlite3", "orders.sqlite3-wal", "orders.sqlite3-shm", "orders.sqlite3-journal"}
        listing = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.name not in db}
        assert _path(c) in listing                                     # the interlock record is compared too
        await c.aclose()
        c.orders.close()
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_SELL_UNSAVED)], said
        after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.name not in db}
        assert after == listing                                        # the interlock file included
    run(go())


# ------------------------------------------------------------------ the process exit code

def _fake_scheduler(monkeypatch, broker):
    from stock_agent import __main__ as entrypoint

    class Agent:
        def __init__(self, config):
            self.broker = broker

        async def run(self):
            await asyncio.sleep(0)

        def shutdown(self):
            pass
    monkeypatch.setattr(entrypoint, "StockAgentScheduler", Agent)
    monkeypatch.setattr(entrypoint, "load_settings", lambda **k: object())
    monkeypatch.setattr(entrypoint, "configure_logging", lambda s: None)
    return entrypoint


@pytest.mark.parametrize("outcome,code", [
    ("held_write_failed", 75), ("held", None), ("clean", None),      # the cl.SHUTDOWN_* values
    ("unchanged", None), ("clean_write_failed", None), ("alpaca", None)])
def test_c_7_main_exits_75_only_when_the_durable_hold_was_not_saved(tmp_path, monkeypatch, outcome, code):
    assert {cl.SHUTDOWN_HELD_WRITE_FAILED, cl.SHUTDOWN_HELD, cl.SHUTDOWN_CLEAN, cl.SHUTDOWN_UNCHANGED,
            cl.SHUTDOWN_CLEAN_WRITE_FAILED} == {"held_write_failed", "held", "clean", "unchanged", "clean_write_failed"}
    assert cl.HELD_WRITE_FAILED_EXIT == 75
    broker = SimpleNamespace() if outcome == "alpaca" else SimpleNamespace(shutdown_outcome=outcome)
    entrypoint = _fake_scheduler(monkeypatch, broker)
    monkeypatch.setattr(entrypoint.Config, "from_settings", lambda s: SimpleNamespace(DATA_DIR=tmp_path))
    if code is None:
        assert entrypoint.main() is None
    else:
        with pytest.raises(SystemExit) as ex:
            entrypoint.main()
        assert ex.value.code == code
    assert not (tmp_path / "agent.lock").read_bytes()               # the lock file exists, released


def test_c_7_an_alpaca_broker_does_not_import_ibkr_at_exit(tmp_path):
    code = ("import sys, types\n"
            "from stock_agent import __main__ as m\n"
            "before = 'stock_agent.ibkr.client' in sys.modules\n"
            "assert m._shutdown_exit_code(types.SimpleNamespace(broker=types.SimpleNamespace())) is None\n"
            "assert m._shutdown_exit_code(types.SimpleNamespace()) is None\n"
            "print(before, 'stock_agent.ibkr.client' in sys.modules)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         cwd=str(tmp_path), env={"PYTHONPATH": _pythonpath(), "PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr[-500:]
    before, after = out.stdout.split()
    assert after == before                                          # no IBKR import caused by the exit check


# ------------------------------------------------------------------ C7: a REAL process path

_C7_CHILD = r'''
import asyncio, os, sys, threading, time
from types import SimpleNamespace
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from stock_agent.ibkr import write_interlock as wil
from stock_agent import __main__ as entrypoint
from tests.test_ibkr_equity import _MARKER, write_marker
from tests.test_ibkr_c_retire import _path
blocked = threading.Event()
real_fsync = os.fsync

def fsync(fd):
    if threading.current_thread().name == "ibkr-latch-retry":
        blocked.set()
        threading.Event().wait()          # blocked at the OS boundary, forever
    return real_fsync(fd)

def _test_env():
    """The test-suite environment of tests/conftest.py (autouse fixtures), for this process."""
    from stock_agent.ibkr import entry_fence, orders_store
    from tests.ibkr_admission_shim import install
    os.environ.setdefault("IBKR_EXPECTED_REGIME", "regt")
    os.environ.setdefault("IBKR_ENTRY_STAGE", "3")
    prod = entry_fence.fresh_state
    entry_fence.fresh_state = lambda: {**prod(), "stage": 3}
    entry_fence.STAGE_CAP = 3
    real_init = orders_store.SqliteOrderStore.__init__

    def init(self, path=":memory:", *a, **k):
        new = str(path) != ":memory:" and not Path(path).exists()
        real_init(self, path, *a, **k)
        lock = wil.interlock_path(self)
        if new and lock is not None and not lock.exists():
            wil.write_state(lock, wil.CLEAN, by="test-fixture")
    orders_store.SqliteOrderStore.__init__ = init
    install(lambda obj, name, value: setattr(obj, name, value))

async def main(tmp):
    Path(tmp).mkdir()
    (Path(tmp) / "gw").mkdir()
    _MARKER["path"] = write_marker(Path(tmp) / "gw")
    _test_env()
    from tests.test_ibkr_probe_stop_proof import _filled_probe
    _ib, c = await _filled_probe(Path(tmp))   # the real retry worker needs the latch basis
    c.session._say = lambda *a, **k: None
    c.LATCH_RETRY_S = 60.0
    wil.MUTEX_BOT_S = 0.05
    gate = threading.Event(); held = threading.Event()
    def hold():
        with wil.mutex(_path(c), 1.0):
            held.set(); gate.wait(20)
    t = threading.Thread(target=hold, daemon=True); t.start(); held.wait(10)
    c.hold_all_writes("synthetic proof failure")
    if c._latch_retry_task is not None:
        c._latch_retry_task.cancel()
    gate.set(); t.join(10)
    assert c._latch_durable is False
    os.fsync = fsync
    c.LATCH_RETRY_S = 0.01                    # the PRODUCTION retry path dispatches the worker
    c._latch_retry_task = None
    c._schedule_durable_hold_retry()
    for _ in range(1000):
        if blocked.is_set():
            break
        await asyncio.sleep(0.01)
    assert blocked.is_set()
    th = next(t for t in threading.enumerate() if t.name == "ibkr-latch-retry")
    type(c).CLOSE_RETRY_BOUND_S = 0.3
    await c.aclose()
    return c, th

t0 = time.monotonic()
c, th = asyncio.run(main(sys.argv[2]))
print("ALIVE", th.is_alive(), "OUTCOME", c.shutdown_outcome, "T", round(time.monotonic() - t0, 2), flush=True)
code = entrypoint._shutdown_exit_code(SimpleNamespace(broker=c))
sys.exit(code)
'''


def test_c_7_a_real_process_exits_75_in_bound_while_the_worker_stays_blocked(tmp_path):
    """Risk C7: no executor thread joins the worker, so asyncio.run's teardown never waits for
    it: the worker stays blocked at the OS boundary and the process still exits 75 in bound."""
    child = tmp_path / "child.py"
    child.write_text(_C7_CHILD)
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": _pythonpath(), "HOME": str(tmp_path)}
    t0 = time.monotonic()
    try:
        out = subprocess.run([sys.executable, str(child), str(WT), str(tmp_path / "d")], capture_output=True,
                             text=True, timeout=60, cwd=str(tmp_path), env=env)
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"the process did not exit: {(e.stderr or b'')[-800:]!r}")
    elapsed = time.monotonic() - t0
    assert out.returncode == 75, (out.returncode, out.stdout[-500:], out.stderr[-1500:])
    assert "ALIVE True OUTCOME held_write_failed" in out.stdout, out.stdout
    assert elapsed < 45, elapsed


# ------------------------------------------------------------------ C3/C5: the bound, no straggler receipt

@pytest.mark.parametrize("site", ["temp_fsync", "replace_under_the_close_lock", "dir_fsync_under_the_gate"])
def test_c_8_a_retry_worker_close_cannot_join_fails_closed_with_no_receipt(tmp_path, monkeypatch, caplog, site):
    """Risk on B4 (1) / C3 / C5: the latch's durable write loses a really contended flock
    (another process); its real retry worker then really blocks at the OS boundary (its temp
    fsync; its os.replace, under the close-request lock; its directory fsync, under the
    publication gate and the flock). The one close bound fails closed: the typed failure
    (exit 75), no "verified" log or page ever (not even once the straggler reads its HOLD
    back), never clean, and close returns in bounded time."""
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_b3 import _contended_latch

    real_fsync, real_replace = os.fsync, os.replace
    gate, inside = threading.Event(), threading.Event()
    seen = {}

    def in_worker():
        return threading.current_thread().name == "ibkr-latch-retry"

    def block():
        inside.set()
        gate.wait(10)

    def fsync(fd):
        if in_worker() and (stat.S_ISDIR(os.fstat(fd).st_mode) == (site == "dir_fsync_under_the_gate")) \
                and site != "replace_under_the_close_lock":
            block()
        return real_fsync(fd)

    def replace(src, dst, *a, **k):
        if in_worker() and site == "replace_under_the_close_lock":
            block()
        return real_replace(src, dst, *a, **k)

    async def body(c, path, release, proc):
        says = _says(c)
        c.LATCH_RETRY_S = 60.0                                  # only the worker below retries
        c.hold_all_writes("synthetic proof failure")
        assert c.durable_hold_verified() is False
        release.set()
        proc.join(20)
        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "replace", replace)
        th = c._dispatch_retry_worker(c._publish_latch_verified)
        assert th is not None and inside.wait(10), "the retry worker never reached the blocking site"
        n = len(says)
        monkeypatch.setattr(type(c), "CLOSE_RETRY_BOUND_S", 0.3, raising=False)
        try:
            t0 = time.monotonic()
            await c.aclose()
            seen["elapsed"] = time.monotonic() - t0
            seen["alive_at_close"] = th.is_alive()
            seen["outcome"] = c.shutdown_outcome
            seen["verified_at_close"] = c.durable_hold_verified()
            seen["crit"] = [b for lvl, _t, b, _k in says[n:] if lvl == "critical"]
        finally:
            gate.set()
            th.join(10)
            await asyncio.sleep(0.05)                       # the owner loop runs the worker's notification
            monkeypatch.undo()
        seen.update(alive=th.is_alive(), verified=c.durable_hold_verified(), outcome_after=c.shutdown_outcome,
                    titles=[t for _l, t, _b, _k in says], state=_rec(c)["state"],
                    bodies=[b for _l, _t, b, k in says if k == PAGE_KEY])
    with caplog.at_level("INFO"):
        _contended_latch(tmp_path, body)
    assert seen["elapsed"] < 3.0 and seen["alive_at_close"], seen   # bounded although the worker is blocked
    assert seen["outcome"] == seen["outcome_after"] == cl.SHUTDOWN_HELD_WRITE_FAILED, seen
    assert seen["verified_at_close"] is False and seen["verified"] is False, seen
    assert any(pp.LATCH_UNVERIFIED_TEXT in b for b in seen["crit"]), seen
    assert seen["bodies"] == [_body(cl._CAUSE_TIMEOUT)], seen
    assert not any("verified" in t for t in seen["titles"]), seen   # no straggler receipt
    assert not any("now verified" in r.getMessage() for r in caplog.records)
    assert not seen["alive"] and seen["state"] != wil.CLEAN, seen


def test_c_5_a_worker_that_verifies_while_live_is_published_by_the_owning_loop(tmp_path, caplog):
    """Risk C5 control: the worker commits only its result; the "now verified" log and page
    come from the owning loop thread, once, while the client is still live."""
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        says = _says(c)
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        release.set()
        proc.join(20)
        loop_thread = threading.get_ident()
        where = []
        real = c.session._say

        def say(level, title, body, key=None):
            where.append(threading.get_ident())
            return real(level, title, body, key)
        c.session._say = say
        done = asyncio.get_running_loop().create_future()

        def on_done():
            c._publish_latch_verified()
            done.set_result(None)
        th = c._dispatch_retry_worker(on_done)
        await asyncio.wait_for(done, 10)
        th.join(5)
        c._publish_latch_verified()                              # once only
        seen.update(titles=[t for _l, t, _b, _k in says], where=where, loop=loop_thread,
                    durable=c._latch_durable)
    with caplog.at_level("INFO"):
        _contended_latch(tmp_path, body)
    assert seen["durable"] is True
    assert seen["titles"].count("IBKR: durable hold verified") == 1, seen
    assert set(seen["where"]) == {seen["loop"]}, seen
    assert sum("now verified" in r.getMessage() for r in caplog.records) == 1


def test_c_8_control_a_worker_that_finishes_in_time_is_joined_and_retired(tmp_path, monkeypatch):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        th = threading.Thread(target=lambda: None, daemon=True)
        with c._retry_cv:
            c._retry_workers.append(th)
        th.start()
        monkeypatch.setattr(type(c), "CLOSE_RETRY_BOUND_S", 5.0, raising=False)
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_CLEAN
        assert _rec(c)["state"] == wil.CLEAN
    run(go())


# ------------------------------------------------------------------ Security C8: the incident path

def _svc(tmp_path, sink):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _svc2
    return _svc2(tmp_path, sink, _NoTg(), _Clock())


def _wire(svc, c):
    """The REAL Scheduler._wire_broker_alerts / _queue_ledger_alert on a minimal holder."""
    from stock_agent.scheduler import StockAgentScheduler
    from tests.test_ibkr_b7 import _sched
    s = _sched(svc)
    s.broker = c
    c.session.alert = None
    StockAgentScheduler._wire_broker_alerts(s)
    assert c.session.alert is not None


def test_c_8_i_the_key_is_an_incident_key_routed_to_the_durable_store(tmp_path):
    from stock_agent.probe_policy import HOLD_PAGE_KEYS, is_incident_page_key
    from tests.test_ibkr_b7 import _Sink
    assert PAGE_KEY in HOLD_PAGE_KEYS and is_incident_page_key("ibkr:" + PAGE_KEY)
    svc = _svc(tmp_path, _Sink([False]))

    async def go():
        _ib, c = await _armed_client(tmp_path / "a")
        _wire(svc, c)
        c._hold_unsaved = True
        await c.aclose()
    (tmp_path / "a").mkdir()
    run(go())
    assert [it.event.key for it in svc.incidents.items] == ["ibkr:" + PAGE_KEY]
    assert not any((it.event.key or "").endswith(PAGE_KEY) for it in svc.outbox)
    assert [it.event.body for it in svc.incidents.items] == [_body(cl._CAUSE_HOLD_UNSAVED)]   # (iv)


def test_c_8_ii_raised_at_close_while_open_it_is_admitted_and_persisted_before_stop(tmp_path, monkeypatch):
    from tests.test_ibkr_b7 import _Sink
    svc = _svc(tmp_path, _Sink([False]))
    store = tmp_path / "alert_incidents.json"
    seen = {}

    async def go():
        (tmp_path / "a").mkdir()
        _ib, c = await _armed_client(tmp_path / "a")
        _wire(svc, c)
        svc.start_incident_delivery()
        try:
            _row_latch_unverified(c, monkeypatch)
            await c.aclose()
            seen["on_disk_before_stop"] = store.exists() and PAGE_KEY in store.read_text()
            seen["items"] = [(it.event.key, it.durable) for it in svc.incidents.items
                             if it.event.key == "ibkr:" + PAGE_KEY]
        finally:
            seen["report"] = await svc.stop_incident_delivery()
    run(go())
    assert seen["items"] == [("ibkr:" + PAGE_KEY, True)], seen
    assert seen["on_disk_before_stop"] is True, seen
    assert seen["report"]["refused"] == {} and seen["report"]["final_save"] is True, seen


def test_c_8_iii_a_refused_admission_at_close_is_counted_and_the_seal_is_unclean(tmp_path, monkeypatch, caplog):
    from stock_agent.incident_delivery import DEGRADED_FULL, MAX_ITEMS
    from tests.test_ibkr_b7 import _Out, _sched
    svc = _svc(tmp_path, _Out(ok=False, status_code=500, error="x"))
    seen = {}

    async def go():
        (tmp_path / "a").mkdir()
        _ib, c = await _armed_client(tmp_path / "a")
        _wire(svc, c)
        svc.start_incident_delivery()
        try:
            s = _sched(svc)
            for i in range(MAX_ITEMS):                       # the store is full
                await s._alert("critical", "SPYX: IBKR probe filled, stop not verified", f"family page {i:02d}",
                               key=f"probe-stop:sa-probe-{i:012d}")
            _row_latch_unverified(c, monkeypatch)
            said = []
            real = c.session.alert
            c.session.alert = lambda lv, t, b, k: (said.append(k), real(lv, t, b, k))
            full_before = svc.incidents.refused.get(DEGRADED_FULL, 0)
            await c.aclose()
            seen["refused_by_close"] = svc.incidents.refused.get(DEGRADED_FULL, 0) - full_before
            seen["said"] = said
            seen["keys"] = [it.event.key for it in svc.incidents.items]
        finally:
            seen["report"] = await svc.stop_incident_delivery()
    with caplog.at_level("INFO"):
        run(go())
    assert seen["said"] == ["ibkr:" + PAGE_KEY] and "ibkr:" + PAGE_KEY not in seen["keys"], seen
    assert seen["refused_by_close"] == 1, seen                     # THIS page's refusal is counted
    assert seen["report"]["refused"].get(DEGRADED_FULL, 0) >= 1, seen
    assert any("Incident page delivery sealed" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)


def test_c_8_every_shutdown_page_is_raised_before_incident_delivery_stops():
    """Security C8: the scheduler closes the broker (where the page is raised synchronously)
    strictly before it stops incident delivery."""
    import inspect

    from stock_agent.scheduler import StockAgentScheduler
    src = inspect.getsource(StockAgentScheduler)
    close_at = src.find('close = getattr(broker, "aclose", None)')
    stop_at = src.find("await self._cleanup_incident_delivery()", close_at)
    assert 0 <= close_at < stop_at, (close_at, stop_at)


def test_c_l1_a_close_request_without_a_deadline_is_bounded_by_the_default(tmp_path):
    """Lead L1 (c): no unbounded wait. ``_request_close()`` with no deadline (the B4 test
    helper's call) waits at most CLOSE_RETRY_BOUND_S for a ``_retry_cv`` held by a worker
    thread, then fails closed (False) with the close flag set."""
    async def go():
        _ib, c = await _armed_client(tmp_path)
        _says(c)
        c.CLOSE_RETRY_BOUND_S = 0.3
        held, release = threading.Event(), threading.Event()

        def worker():
            with c._retry_cv:
                held.set()
                release.wait(20)
        th = threading.Thread(target=worker, daemon=True)
        th.start()
        assert held.wait(5)
        try:
            t0 = time.monotonic()
            got = c._request_close()
            took = time.monotonic() - t0
        finally:
            release.set()
            th.join(5)
        assert got is False and c._closing is True and took < 3.0, (got, took)
        await c.aclose()
    run(go())
