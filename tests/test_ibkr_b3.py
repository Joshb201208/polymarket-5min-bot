"""B3: corrections on df08ece (Risk BLOCK list, 4 Dec). Synthetic fixtures only.

(1) Under the flock: the durable "possibly handed" journal line first, then fresh file
    witnesses, then the pure in-memory clock / generation / mark checks as the LAST
    operation before the transport write (real SDK, exact frame path).
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import os

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401

_NY = ZoneInfo("America/New_York")


def _journal(c):
    p = wil.handed_path(wil.interlock_path(c.orders))
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def _lane(c, clock):
    """A probe lane exactly as the final check leaves it, on the real-SDK client: the
    inventory check is stubbed (covered by b2_engine); everything else is the real gate."""
    now = clock["wall"]
    c.now = lambda: clock["wall"]
    c.session._mono = lambda: clock["mono"]
    c._probe_inventory_now = lambda lane, gen: None
    c._entry_pause = None
    return {"spent_block": dict(c.session.entry_blocks), "sink_wall0": now, "consumed_at": now,
            "session": now.astimezone(_NY).date().isoformat(), "not_after": now + timedelta(minutes=5),
            "quote_at": now, "sink_t0": clock["mono"] - 0.1, "file_witness": c._sink_files_witness()}


def _case(tmp_path, monkeypatch, during_journal=None, during_marker=None, sent=False, match=None):
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            from datetime import datetime, timezone
            clock = {"wall": datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc), "mono": 1000.0}
            lane = _lane(c, clock)
            gen = c.session.connection_generation
            real_rec = wil.record_handed

            def rec(path, entry):
                real_rec(path, entry)
                if entry.get("kind") == "order" and during_journal is not None:
                    during_journal(c, clock, lane)
            monkeypatch.setattr(wil, "record_handed", rec)
            if during_marker is not None:
                real_m = c._sink_marker
                n = {"calls": 0}

                def m():
                    n["calls"] += 1
                    if _journal(c):                 # only the read after the journal line
                        during_marker(c, clock, lane)
                    return real_m()
                c._sink_marker = m
            k, o = _rs_k(lib), _rs_o(lib)
            sink = c._probe_sink_gate(lane, "sa-x-ps", gen)
            if sent:
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o), sink=sink)
                assert len(t.frames) == 1 and c._all_writes_latch is None
                kinds = [e["kind"] for e in _journal(c)]
                assert kinds == ["order"], kinds
                assert "possibly handed" in _journal(c)[0].get("status", "")
            else:
                with pytest.raises(BrokerError) as ei:
                    c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o), sink=sink)
                assert t.frames == [], "a frame reached the transport after the clocks crossed"
                assert "not sent" in str(ei.value) and c._all_writes_latch is not None
                if match:
                    assert match in str(ei.value), str(ei.value)
                kinds = [e["kind"] for e in _journal(c)]
                assert kinds == ["order", "late_refused"], kinds       # the possible line stays
        finally:
            await _rs_close(c, rc)
    run(go())


def test_b3_1_control_nothing_moves_one_frame_and_one_possibly_handed_line(tmp_path, monkeypatch):
    _case(tmp_path, monkeypatch, sent=True)


def test_b3_1_both_clocks_advanced_inside_the_journal_fsync_refuse(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        clock["mono"] += 0.6
        clock["wall"] = lane["not_after"] + timedelta(seconds=1)
    _case(tmp_path, monkeypatch, during_journal=adv)


def test_b3_1_wall_only_crossing_not_after_inside_the_fsync_refuses(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        clock["wall"] = lane["not_after"]
    _case(tmp_path, monkeypatch, during_journal=adv, match="not_after")


def test_b3_1_wall_only_quote_age_crossing_inside_the_fsync_refuses(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        clock["wall"] = lane["quote_at"] + timedelta(seconds=61)
    _case(tmp_path, monkeypatch, during_journal=adv, match="quote")


def test_b3_1_mono_only_residual_crossing_inside_the_fsync_refuses(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        clock["mono"] = lane["sink_t0"] + 0.5001
    _case(tmp_path, monkeypatch, during_journal=adv, match="since the final check")


def test_b3_1_generation_change_inside_the_fsync_refuses(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        c.session.connection_generation += 1
    _case(tmp_path, monkeypatch, during_journal=adv)


def test_b3_1_a_marker_replaced_inside_the_fsync_refuses(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        p = Path(_MARKER["path"])
        st = p.stat()
        import os
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
    _case(tmp_path, monkeypatch, during_journal=adv, match="marker file changed")


def test_b3_1_clocks_moving_during_the_file_witness_reads_refuse(tmp_path, monkeypatch):
    def adv(c, clock, lane):
        clock["mono"] += 0.6
    _case(tmp_path, monkeypatch, during_marker=adv, match="since the final check")


# ------------------------------------------------------- (2) no SQLite / file under the stop sink

def _stop_case(tmp_path, change, *, sent):
    from stock_agent.probe_policy import probe_stop_cid
    from tests.test_ibkr_b2_grant import _binding
    from tests.test_ibkr_hold_all_writes import _latch, _probe, _stop_req

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ev, b = _binding(c)
            n = len(ib.placed)
            state = {"in_sink": False, "io": []}
            real_lookup, real_read = c.orders.lookup, wil.read_record
            real_mk = c._probe_stop_sink

            def mk(cid):
                inner = real_mk(cid)

                def sink():
                    state["in_sink"] = True
                    try:
                        return inner()
                    finally:
                        state["in_sink"] = False
                return sink
            c._probe_stop_sink = mk

            def lookup(*a, **kw):
                if state["in_sink"]:
                    state["io"].append("sqlite")
                    raise RuntimeError("SQLite under the sink flock")
                return real_lookup(*a, **kw)

            def read(*a, **kw):
                if state["in_sink"]:
                    state["io"].append("interlock")
                    raise RuntimeError("interlock re-read under the sink flock")
                return real_read(*a, **kw)
            c.orders.lookup = lookup
            wil.read_record = read
            try:
                with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                    if change is not None:
                        change(c._probe_trade)
                    if sent:
                        await c.submit_order(_stop_req(probe_stop_cid(c._probe_ref)))
                    else:
                        with pytest.raises(BrokerError, match="not sent"):
                            await c.submit_order(_stop_req(probe_stop_cid(c._probe_ref)))
            finally:
                wil.read_record = real_read
            assert state["io"] == [], f"blocking I/O under the stop sink: {state['io']}"
            if sent:
                assert len(ib.placed) == n + 1 and _latch(c) is None
            else:
                assert len(ib.placed) == n and _latch(c) is not None
                assert c.probe_grant_rejected() is not None and c._probe_stop_grant is None
        finally:
            await c.aclose()
    run(go())


def test_b3_2_the_stop_sink_reads_no_sqlite_and_no_interlock_file_and_sends(tmp_path):
    _stop_case(tmp_path, None, sent=True)


def _contradicting_event(t):
    import types
    log = list(getattr(t, "log", []) or [])
    t.log = log + [types.SimpleNamespace(status="Filled"), types.SimpleNamespace(status="Cancelled")]


def _filled_not_one(t):
    t.orderStatus.filled = 0


def test_b3_2_a_raw_status_event_contradicting_filled_rejects_the_grant(tmp_path):
    _stop_case(tmp_path, _contradicting_event, sent=False)


def test_b3_2_filled_must_be_exactly_one_at_the_sink(tmp_path):
    _stop_case(tmp_path, _filled_not_one, sent=False)


# ------------------------------------------------------- (3) strict-B: one original deadline

def _fake_proofs(c, *steps):
    from stock_agent.ibkr.client import ProofPending
    import asyncio
    starts = []

    async def proof(*a, **k):
        starts.append(1)
        delay, result = steps[min(len(starts), len(steps)) - 1]
        if delay:
            await asyncio.sleep(delay)
        return ProofPending(result) if result else None
    c._probe_stop_proof = proof
    return starts


def test_b3_3_no_re_read_starts_once_the_original_deadline_is_reached(tmp_path):
    from tests.test_ibkr_b2_engine import _pending_stop

    async def go():
        ib, c, s, _ = await _pending_stop(tmp_path)
        try:
            c.PROBE_STOP_WAIT_S, c.PROBE_STOP_POLL_S = 0.1, 1.0      # the sleep reaches the deadline
            starts = _fake_proofs(c, (0, "the probe's own stop is still in its initial PendingSubmit"),
                                  (0.05, None))
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and "PendingSubmit" in why, why
            assert len(starts) == 1, "a re-read started after the original deadline"
            assert c._probe_last_proof is False
        finally:
            await c.aclose()
    run(go())


def test_b3_3_a_positive_completing_after_the_deadline_is_not_accepted(tmp_path):
    from tests.test_ibkr_b2_engine import _pending_stop

    async def go():
        ib, c, s, _ = await _pending_stop(tmp_path)
        try:
            c.PROBE_STOP_WAIT_S, c.PROBE_STOP_POLL_S = 0.05, 0.01
            _fake_proofs(c, (0.15, None))                            # a late positive
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and "deadline" in why, why
            assert c._probe_last_proof is False
        finally:
            await c.aclose()
    run(go())


def test_b3_3_pending_submit_needs_an_explicit_zero_filled(tmp_path):
    from tests.test_ibkr_b2_engine import _flip_later, _pending_stop

    async def go():
        ib, c, s, reads = await _pending_stop(tmp_path)
        try:
            s.orderStatus.filled = None                              # absent, not zero
            _flip_later(ib, s, 0.02)
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and len(reads) == 1, (why, len(reads))
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- (4) possibly handed; crash-durable journal

def test_b3_4_first_creation_of_the_journal_fsyncs_its_directory(tmp_path, monkeypatch):
    import os
    import stat

    p = tmp_path / "orders.db.write-interlock"
    synced = []
    real = os.fsync

    def spy(fd):
        synced.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        return real(fd)
    monkeypatch.setattr(os, "fsync", spy)
    wil.record_handed(p, {"kind": "order", "ref": "sa-0001"})
    assert synced == ["file", "dir"], synced
    synced.clear()
    wil.record_handed(p, {"kind": "order", "ref": "sa-0002"})
    assert synced == ["file", "dir"], synced           # B4 (risk on 3721d2e (2)): every append


def test_b3_4_a_failed_directory_fsync_raises_so_nothing_is_sent(tmp_path, monkeypatch):
    import os
    import stat

    p = tmp_path / "orders.db.write-interlock"
    real = os.fsync

    def failing(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic directory fsync failure")
        return real(fd)
    monkeypatch.setattr(os, "fsync", failing)
    with pytest.raises(OSError):
        wil.record_handed(p, {"kind": "order", "ref": "sa-0001"})


def test_b3_4_the_operator_verb_says_possibly_handed_never_were_handed(tmp_path):
    import io

    from stock_agent import ibkr_operator as op

    p = tmp_path / (op.ORDER_DB + ".write-interlock")
    rec = wil.write_state(p, wil.RUNNING, epoch_id="e-0001")
    wil.record_handed(p, {"kind": "order", "msg": 3, "op": "submit", "ref": "sa-probe-000000000001",
                          "epoch": rec.get("epoch_id"), "gen": 1, "pid": 1, "at": "2026-12-04T00:00:00+00:00"})

    class Cfg:
        DATA_DIR = str(tmp_path)
        BROKER = "ibkr"
    alerts = []

    class Alerts:
        def alert(self, *a, **k):
            alerts.append(a)

        async def flush(self):
            pass
    out = io.StringIO()
    assert op._hold_all_writes(tmp_path, "operator", "pause", Cfg(), lambda c: Alerts(), out) == 0
    got = json.loads(out.getvalue())
    body = alerts[0][2]
    assert "possibly handed" in body and "were handed" not in body.replace("were possibly handed", ""), body
    assert "possibly handed" in got["handed"]["meaning"]


# ------------------------------------------------------- (5) close label; bounded durable-HELD retry

@pytest.mark.parametrize("proven", [True, False])
def test_b3_5_a_post_probe_close_never_labels_an_earlier_proof_as_current(tmp_path, proven):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        path = wil.interlock_path(c.orders)
        await _stop(c)
        if proven:
            assert await c.verify_probe_stop("SPYX", 27) is None
        await c.aclose()
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and rec.get("post_probe")
        assert rec.get("post_probe_proof") != "proven"
        assert rec.get("post_probe_proof") == ("historical" if proven else "unproved")
        assert rec.get("post_probe_proof_current") is False
        if proven:
            assert "historical, not currently proved" in rec.get("why", "")
    run(go())


def _contended_latch(tmp_path, body):
    import multiprocessing

    from tests.test_ibkr_b2_sink import _hold_mutex
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        path = wil.interlock_path(c.orders)
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
        proc.start()
        try:
            assert ready.wait(20)
            c.LATCH_RETRY_S = 0.02
            if c._latch_retry_task is not None:
                c._latch_retry_task.cancel()
            await body(c, path, release, proc)
        finally:
            release.set()
            proc.join(20)
            if not getattr(c, "_closing", False):
                await c.aclose()
    run(go())


def test_b3_5_the_retry_stops_at_the_original_monotonic_deadline(tmp_path):
    async def body(c, path, release, proc):
        import asyncio
        t = {"m": 1000.0}
        c.session._mono = lambda: t["m"]
        c.hold_all_writes("synthetic proof failure")
        assert c._latch_durable is False
        t["m"] += 31.0                                  # past the original window
        release.set()
        proc.join(20)
        await asyncio.sleep(0.2)
        assert c._retry_durable_hold() is False
        assert c._latch_durable is False and not wil.all_writes_held(wil.read_record(path)[0])
    _contended_latch(tmp_path, body)


def test_b3_5_no_retry_after_close_touches_the_record(tmp_path):
    async def body(c, path, release, proc):
        c.hold_all_writes("synthetic proof failure")
        await c.aclose()                                # still contended: the close attempt fails
        before = wil.read_record(path)[0]
        release.set()
        proc.join(20)
        assert c._retry_durable_hold() is False         # a late thread after close
        assert wil.read_record(path)[0] == before, "a retry mutated the record after close"
    _contended_latch(tmp_path, body)


def test_b3_5_a_hold_of_a_foreign_epoch_is_never_read_as_this_processes_durable_hold(tmp_path):
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            path = wil.interlock_path(c.orders)
            wil.write_state(path, wil.HELD, all_writes=True, epoch_id="e-0000-foreign")
            c.hold_all_writes("synthetic proof failure")
            assert c._all_writes_latch is not None
            assert c._latch_durable is False, "success read from the record subtype of a foreign epoch"
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- (6) one q7b page, verified vs unverified

def _q7b_engine(world, tmp_path, monkeypatch, durable):
    from tests.test_ibkr_b2_engine import _engine_after_probe

    eng, calls, writes, seen = _engine_after_probe(world, tmp_path, monkeypatch)
    if durable is None:
        del eng.broker.durable_hold_verified               # an adapter without the status
    else:
        eng.broker.durable_hold_verified = lambda: durable
    return eng, calls, writes, seen


def _verified_bodies():
    from stock_agent import probe_policy as pp

    return {pp.probe_incident_text(buy_verified=b, stop=s) + "\n\n" + pp.PROBE_STAFFED_TEXT
            for b in (True, False) for s in (pp.PROBE_STOP_REJECTED, pp.PROBE_STOP_CANCEL_CONFIRMED,
                                             pp.PROBE_STOP_UNVERIFIED, pp.PROBE_STOP_NOT_EXECUTED)}


def _q7b_paths():
    def exit_path(eng):
        from tests.exec_helpers import enqueue
        run(eng.exit(enqueue(eng, "SPYX", "sell", rule="model")))

    def cancel_path(eng):
        o = next(o for o in run(eng.broker.list_orders()) if not o.is_terminal)
        with pytest.raises(BrokerError):
            run(eng._cancel_confirm(o))
    return {"exit": exit_path, "cancel": cancel_path}


@pytest.mark.parametrize("path", ["exit", "cancel"])
@pytest.mark.parametrize("durable", [True, False, None])
def test_b3_6_every_q7b_page_is_exactly_the_verified_or_the_local_only_body(world, tmp_path, monkeypatch,
                                                                           path, durable):
    from stock_agent import probe_policy as pp

    eng, calls, writes, seen = _q7b_engine(world, tmp_path, monkeypatch, durable)
    _q7b_paths()[path](eng)
    assert writes == [] and seen, seen
    for body in seen:
        head, _, obs = body.partition("\nObserved: ")
        if durable is True:
            assert head in _verified_bodies(), body
        else:
            assert head == pp.LATCH_UNVERIFIED_TEXT, body
            low = body.lower()
            assert pp.PROBE_STAFFED_TEXT not in body and "stopped" not in low and "flat" not in low, body
        if obs:
            assert obs.rstrip(".") in pp.PROBE_OBSERVED.values() and "\n" not in obs, body


def test_b3_6_the_observed_line_is_only_from_the_fixed_list():
    from stock_agent import probe_policy as pp

    base = pp.probe_q7b_page(durable_verified=False, buy_verified=False, stop=pp.PROBE_STOP_UNVERIFIED)
    assert base == pp.LATCH_UNVERIFIED_TEXT
    assert pp.probe_q7b_page(durable_verified=False, buy_verified=False, stop=pp.PROBE_STOP_UNVERIFIED,
                             observed="/srv/x orderId 12") == base
    got = pp.probe_q7b_page(durable_verified=False, buy_verified=False, stop=pp.PROBE_STOP_UNVERIFIED,
                            observed="write_refused")
    assert got == base + "\nObserved: " + pp.PROBE_OBSERVED["write_refused"] + "."


# ------------------------------------------------------- S-B2-1 raw exception text never reaches latch / page

_SECRETISH = ("/srv/private/data/orders.db", "orderId 4321", "permId 98765", "0000e1d5.65f1a2b3.01.01")


def test_s_b2_1_b_the_latch_strips_paths_and_order_tokens(tmp_path):
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            c.hold_all_writes("synthetic: [Errno 2] No such file: '/srv/private/data/orders.db' "
                              "orderId 4321 permId 98765 execId 0000e1d5.65f1a2b3.01.01")
            text = c._all_writes_latch + json.dumps(wil.read_record(wil.interlock_path(c.orders))[0])
            for tok in ("/srv/private", "4321", "98765", "0000e1d5.65f1a2b3.01.01"):
                assert tok not in text, (tok, text)
        finally:
            await c.aclose()
    run(go())


def test_s_b2_1_a_an_os_error_in_the_stop_lane_reaches_the_hold_as_its_type_name_only(world, tmp_path,
                                                                                    monkeypatch):
    import contextlib

    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import _book

    eng, calls = _engine(world, tmp_path, monkeypatch)

    @contextlib.contextmanager
    def lane(ref, **kw):
        raise OSError(2, "No such file or directory orderId 4321", "/srv/private/data/orders.db")
        yield
    eng.broker.probe_stop_lane = lane
    run(eng.run_ibkr_probe(_book))
    text = " ".join(calls["held"]) + " ".join(b for _s, _t, b in eng.alerts)
    assert calls["held"], "no hold after the lane failed"
    for tok in ("/srv/private", "4321", "No such file"):
        assert tok not in text, (tok, text)


# ------------------------------------------------------- S-B2-2 marker / witness read from the lstat'ed fd

def _marker_files(tmp_path):
    from stock_agent.ibkr import gateway_marker as gm

    mode = tmp_path / "mode"
    for p, (name, want) in zip(gm.marker_paths(mode), gm._EXPECT.items()):
        p.write_text(want)
        p.chmod(0o644)
    return gm, mode


def test_s_b2_2_a_swap_between_lstat_and_open_is_refused(tmp_path, monkeypatch):
    import os

    gm, mode = _marker_files(tmp_path)
    assert gm.marker_state(mode, strict=False).kind == "ok"
    other = tmp_path / "other"
    other.write_text(gm._EXPECT["mode"])
    other.chmod(0o644)
    real_lstat = os.lstat

    def lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        if str(p) == str(mode):
            os.replace(other, mode)                     # swapped right after the lstat
        return st
    monkeypatch.setattr(gm.os, "lstat", lstat)
    got = gm.marker_state(mode, strict=False)
    assert got.kind == "invalid" and "changed while it was opened" in got.reason, got


def test_s_b2_2_owner_and_mode_come_from_the_open_descriptor(tmp_path, monkeypatch):
    import os

    gm, mode = _marker_files(tmp_path)
    real_lstat = os.lstat

    def lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        if str(p) == str(mode):
            os.chmod(mode, 0o666)                       # loosened between the lstat and the open
        return st
    monkeypatch.setattr(gm.os, "lstat", lstat)
    got = gm.marker_state(mode, strict=False)
    assert got.kind == "invalid" and "writable" in got.reason, got


def test_s_b2_2_a_fifo_witness_never_blocks_and_raises(tmp_path):
    import os

    from stock_agent.ibkr import gateway_marker as gm

    f = tmp_path / "fifo"
    os.mkfifo(f)
    with pytest.raises(OSError):
        gm.file_witness([f])
    assert gm.marker_state(f, strict=False).kind == "invalid"


def test_s_b2_2_the_witness_reads_the_whole_file_and_includes_mode_and_owner(tmp_path, monkeypatch):
    import os

    from stock_agent.ibkr import gateway_marker as gm

    p = tmp_path / "w"
    p.write_bytes(b"x" * 100)
    real_read = os.read
    monkeypatch.setattr(gm.os, "read", lambda fd, n: real_read(fd, min(n, 7)))   # short reads
    w1 = gm.file_witness([p])[0]
    p2 = tmp_path / "w2"
    p2.write_bytes(b"x" * 7 + b"y" * 93)
    w2 = gm.file_witness([p2])[0]
    assert w1[-1] != w2[-1], "a short read hashed only the first chunk"
    st = os.stat(p)
    assert st.st_mode in w1 and st.st_uid in w1


def test_s_b2_2_a_size_mismatch_during_the_read_raises(tmp_path, monkeypatch):
    import os

    from stock_agent.ibkr import gateway_marker as gm

    p = tmp_path / "w"
    p.write_bytes(b"x" * 100)
    real_read = os.read
    calls = {"n": 0}

    def short(fd, n):
        calls["n"] += 1
        return real_read(fd, 50) if calls["n"] == 1 else b""   # truncated under us
    monkeypatch.setattr(gm.os, "read", short)
    with pytest.raises(OSError):
        gm.file_witness([p])


# ------------------------------------------------------- S-B2-4 the handed journal: regular, 0600, capped

def test_s_b2_4_a_fifo_journal_never_blocks_the_record_or_the_read(tmp_path):
    import os
    import threading

    base = tmp_path / "write_interlock.json"
    os.mkfifo(wil.handed_path(base))
    out = {}

    def go():
        try:
            wil.record_handed(base, {"kind": "order", "ref": "r-0000"})
        except OSError as e:
            out["rec"] = type(e).__name__
        out["read"] = wil.read_handed(base)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "a FIFO journal blocked"
    assert "rec" in out and out["read"][1], out


def test_s_b2_4_a_looser_existing_journal_is_tightened_to_0600(tmp_path):
    import os
    import stat

    base = tmp_path / "write_interlock.json"
    hp = wil.handed_path(base)
    hp.write_text("")
    hp.chmod(0o644)
    wil.record_handed(base, {"kind": "order", "ref": "r-0000"})
    assert stat.S_IMODE(os.stat(hp).st_mode) == 0o600


def test_s_b2_4_an_oversized_journal_read_is_capped_and_fails_closed(tmp_path, monkeypatch):
    base = tmp_path / "write_interlock.json"
    hp = wil.handed_path(base)
    hp.write_bytes(b"{}\n" * 100)
    monkeypatch.setattr(wil, "HANDED_MAX_BYTES", 64, raising=False)
    entries, err = wil.read_handed(base)
    assert err and "may be at IBKR" in err and entries == [], (entries, err)


# ------------------------------------------------------- R5 refinements: bound = min(...), close joins the worker

def test_b3_5_an_earlier_close_or_safety_deadline_wins_over_the_30s_ceiling(tmp_path):
    async def body(c, path, release, proc):
        import asyncio
        t = {"m": 1000.0}
        c.session._mono = lambda: t["m"]
        c.hold_all_writes("synthetic proof failure")
        assert c._latch_durable is False
        c.bound_latch_retry(1005.0)                     # an earlier original deadline
        c.bound_latch_retry(1100.0)                     # a later one never extends the bound
        t["m"] = 1010.0                                 # inside 30 s, past the earlier deadline
        release.set()
        proc.join(20)
        await asyncio.sleep(0.2)
        assert c._retry_durable_hold() is False
        assert c._latch_durable is False and not wil.all_writes_held(wil.read_record(path)[0])
    _contended_latch(tmp_path, body)


def _dhv(c):
    """The adapter's durable status (fallback to the raw flag only so a missing method at an
    older commit fails on behaviour, not on the attribute)."""
    f = getattr(c, "durable_hold_verified", None)
    return f() if callable(f) else (c._all_writes_latch is not None and c._latch_durable is True)


def _close_joins_worker(tmp_path, monkeypatch, where):
    import asyncio
    import threading
    import time

    from stock_agent.ibkr import client as cl
    out = {}

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0                          # only the worker thread attempts here
        c.hold_all_writes("synthetic proof failure")
        assert c._latch_durable is False
        release.set()
        proc.join(20)
        await asyncio.sleep(0.05)
        real_read = cl.wil.read_record
        worker = {"cas": 0}
        reads = {"n": 0}
        inside = threading.Event()

        def read_record(p, *a, **k):
            if threading.current_thread().name == "b3-retry-worker":
                reads["n"] += 1
                if reads["n"] == (1 if where == "before_cas" else 2):
                    inside.set()
                    end = time.monotonic() + 5
                    while not getattr(c, "_closing", False) and time.monotonic() < end:
                        time.sleep(0.005)
                    time.sleep(0.05)
            return real_read(p, *a, **k)

        real_replace = cl.wil.os.replace

        def replace(src, dst, *a, **k):
            # B4 (risk on 3721d2e (1)): the publication is the atomic replace onto the
            # interlock path, whichever helper performs it (count it, not the CAS helper)
            if threading.current_thread().name == "b3-retry-worker" and str(dst) == str(path):
                worker["cas"] += 1
                worker["after_close"] = getattr(c, "_closing", False)
            return real_replace(src, dst, *a, **k)
        monkeypatch.setattr(cl.wil, "read_record", read_record)
        monkeypatch.setattr(cl.wil.os, "replace", replace)
        th = threading.Thread(target=c._retry_durable_hold, name="b3-retry-worker", daemon=True)
        th.start()
        assert inside.wait(5), "the worker never entered the attempt"
        await c.aclose()                                # close begins while the worker is inside
        th.join(5)
        before = real_read(path)[0]
        c._retry_durable_hold()                         # a late call after close
        out.update(worker=dict(worker), durable=c._latch_durable, verified=_dhv(c),
                   alive=th.is_alive(), late_wrote=real_read(path)[0] != before)
    _contended_latch(tmp_path, body)
    return out


def test_b3_5_a_worker_inside_its_attempt_when_close_begins_never_writes_afterwards(tmp_path, monkeypatch):
    got = _close_joins_worker(tmp_path, monkeypatch, "before_cas")
    assert not got["alive"], got
    assert got["worker"]["cas"] == 0, f"the worker wrote after close began: {got}"
    assert got["late_wrote"] is False, got


def test_b3_5_a_worker_that_wrote_before_close_never_upgrades_the_receipt_after_close_began(tmp_path,
                                                                                            monkeypatch):
    got = _close_joins_worker(tmp_path, monkeypatch, "after_cas")
    assert not got["alive"], got
    assert got["worker"]["cas"] == 1 and got["worker"]["after_close"] is False, got
    assert got["durable"] is False and got["verified"] is False, f"late upgrade after close began: {got}"
    assert got["late_wrote"] is False, got


# ------------------------------------------------------- Q1 adapter receipt vs engine page

def test_q1_the_verified_adapter_page_is_labelled_a_latch_receipt_only(tmp_path):
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        pages = []
        c.session.alert = lambda *a: pages.append(a)
        try:
            c.hold_all_writes("synthetic proof failure")
            assert _dhv(c) is True
            body = next(a[2] for a in pages if a[1] == "IBKR: every write held")
            from stock_agent import probe_policy as pp
            assert pp.LATCH_RECEIPT_LABEL in body and pp.PROBE_STAFFED_TEXT in body, body
            assert "stopped" not in body.lower(), body
        finally:
            await c.aclose()
    run(go())


def _adapter_after(tmp_path, monkeypatch, upgrade):
    """A real client whose durable all-writes HOLD failed (UNVERIFIED receipt: the CAS
    raised), then either left so (closed) or upgraded by an explicit same-epoch read-back
    (the real bounded retry once the write works again)."""
    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_hold_all_writes import _probe
    held = {}

    async def go():
        ib, c = await _probe(tmp_path)
        pages = []
        c.session.alert = lambda *a: pages.append(a)
        real_cas = cl.wil.cas

        def boom(*a, **k):
            raise OSError("synthetic")
        monkeypatch.setattr(cl.wil, "cas", boom)
        if c._latch_retry_task is not None:
            c._latch_retry_task.cancel()
        c.LATCH_RETRY_S = 60.0                          # no background attempt in this test
        c.hold_all_writes("synthetic proof failure")
        held["first"] = _dhv(c)
        held["pages"] = list(pages)
        if upgrade:
            monkeypatch.setattr(cl.wil, "cas", real_cas)
            assert c._retry_durable_hold() is True
        await c.aclose()                                # (not upgraded: the write still fails at close)
        monkeypatch.setattr(cl.wil, "cas", real_cas)
        held["c"] = c
    run(go())
    return held


@pytest.mark.parametrize("upgrade", [False, True])
def test_q1_an_unverified_adapter_receipt_is_never_overridden_by_the_engine_page(world, tmp_path, monkeypatch,
                                                                                 upgrade):
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_b2_engine import _engine_after_probe

    held = _adapter_after(tmp_path / "adapter", monkeypatch, upgrade)
    assert held["first"] is False
    first = [a[2] for a in held["pages"] if a[1] == "IBKR: every write held"]
    assert first and first[0].endswith(pp.LATCH_UNVERIFIED_TEXT) and pp.PROBE_STAFFED_TEXT not in first[0], first
    eng, calls, writes, seen = _engine_after_probe(world, tmp_path / "engine", monkeypatch)
    eng.broker.durable_hold_verified = lambda: _dhv(held["c"])            # the adapter's own status
    _q7b_paths()["exit"](eng)
    assert seen, seen
    for b in seen:
        head = b.partition("\nObserved: ")[0]
        if upgrade:                                     # explicit same-epoch read-back only
            assert head in _verified_bodies(), b
        else:
            assert head == pp.LATCH_UNVERIFIED_TEXT and pp.PROBE_STAFFED_TEXT not in b, b
            assert "flat" not in b.lower() and "stopped" not in b.lower(), b


# ------------------------------------------------------- lead rulings on B3: strict True; post-probe page

@pytest.mark.parametrize("value", ["yes", 1, "True", [True]])
def test_lead_a_truthy_non_bool_durable_status_is_unverified(world, tmp_path, monkeypatch, value):
    from stock_agent import probe_policy as pp

    eng, calls, writes, seen = _q7b_engine(world, tmp_path, monkeypatch, None)
    eng.broker.durable_hold_verified = lambda: value
    _q7b_paths()["exit"](eng)
    assert seen and all(b.partition("\nObserved: ")[0] == pp.LATCH_UNVERIFIED_TEXT for b in seen), seen


@pytest.mark.parametrize("how", ["control", "cas_fails", "readback_unreadable", "readback_differs"])
def test_lead_the_post_probe_connection_page_has_the_checklist_only_on_a_verified_held(tmp_path, monkeypatch, how):
    from stock_agent import probe_policy as pp
    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        pages = []
        c.session.alert = lambda *a: pages.append(a)
        try:
            assert c._probe_sent and c._interlock_armed
            real_cas, real_read = cl.wil.cas, cl.wil.read_record
            if how == "cas_fails":
                def cas(*a, **k):
                    raise OSError("synthetic")
                monkeypatch.setattr(cl.wil, "cas", cas)
            elif how == "readback_unreadable":
                def read(*a, **k):
                    raise OSError("synthetic")
                monkeypatch.setattr(cl.wil, "read_record", read)
            elif how == "readback_differs":
                def read(*a, **k):
                    rec, err = real_read(*a, **k)
                    return ({**rec, "nonce": "0000000000000000"} if isinstance(rec, dict) else rec), err
                monkeypatch.setattr(cl.wil, "read_record", read)
            c._post_probe_lost(force="synthetic connection loss")
            monkeypatch.setattr(cl.wil, "cas", real_cas)
            monkeypatch.setattr(cl.wil, "read_record", real_read)
            body = next(a[2] for a in pages if a[1] == "IBKR probe: connection changed, all writes held")
            if how == "control":
                assert body.endswith(pp.PROBE_STAFFED_TEXT), body
            else:
                assert body.endswith(". " + pp.LATCH_UNVERIFIED_TEXT) and pp.PROBE_STAFFED_TEXT not in body, body
                low = body.lower()
                assert "stopped" not in low and "flat" not in low and "log in" not in low.replace(
                    "do not log in", ""), body
        finally:
            await c.aclose()
    run(go())


def test_lead_the_post_probe_page_reason_is_page_safe(tmp_path, monkeypatch):
    from stock_agent import probe_policy as pp
    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        pages = []
        c.session.alert = lambda *a: pages.append(a)
        try:
            def cas(*a, **k):
                raise OSError("synthetic")
            monkeypatch.setattr(cl.wil, "cas", cas)
            c._post_probe_lost(force="synthetic loss at /srv/private/data/orders.db orderId 4321 permId 98765")
            body = next(a[2] for a in pages if a[1] == "IBKR probe: connection changed, all writes held")
            assert body.endswith(". " + pp.LATCH_UNVERIFIED_TEXT), body
            for tok in ("/srv/private", "4321", "98765"):
                assert tok not in body and tok not in (c._post_probe_hold or ""), (tok, body)
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- risk on scenario C (stop refused before handoff)

def _adapter_c(tmp_path, how, tamper=None):
    """Real-SDK client after the filled probe: the stop is refused at the lane (``lane``)
    or at its sink (``sink``); ``tamper(c)`` then alters the evidence. Returns
    (probe_stop_not_handed, journal kinds, frames placed after the fill)."""
    from stock_agent.probe_policy import probe_stop_cid
    from tests.test_ibkr_b2_grant import _binding
    from tests.test_ibkr_hold_all_writes import _probe, _stop_req
    out = {}

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            # B4 (risk on 3721d2e (6)): a known probe epoch is required; this fixture's
            # fence snapshot has none, so give it the synthetic one the fence would carry
            ip = wil.interlock_path(c.orders)
            r0 = wil.read_record(ip)[0]
            if not r0.get("epoch_id"):
                r1 = wil.cas(ip, r0["nonce"], r0["state"], expect=r0["state"], epoch_id="0000000000000001")
                if c._interlock_nonce == r0["nonce"]:
                    c._interlock_nonce = r1["nonce"]
            c._fence_rec = wil.read_record(ip)[0]
            c._probe_epoch = c._fence_rec["epoch_id"]      # the epoch the probe BUY's fence read
            ev, b = _binding(c)
            n = len(ib.placed)
            # the probe BUY's own possibly-handed line, as the fence writes it (this fixture
            # fills the BUY without the fenced journal)
            buy = {
                # B5 (risk on B4 (3)): exactly as the fence writes it: placeOrder (msg 3), the
                # probe's own generation, this process
                "kind": "order", "status": "possibly handed (pre-transport; not confirmed)", "msg": 3,
                "op": "submit", "ref": c._probe_ref, "epoch": (c._fence_rec or {}).get("epoch_id"),
                "gen": c._probe_gen, "pid": os.getpid(), "at": "2026-12-01T15:00:00+00:00"}
            wil.record_handed(wil.interlock_path(c.orders), buy)
            c._probe_buy_row = dict(buy)       # B7: the in-memory copy the fence keeps after the append
            if how == "lane":
                b["gen"] = (b["gen"] or 0) + 1
                with pytest.raises(BrokerError, match="not bound"):
                    with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                        pass
            else:
                with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                    _contradicting_event(c._probe_trade)
                    with pytest.raises(BrokerError, match="not sent"):
                        await c.submit_order(_stop_req(probe_stop_cid(c._probe_ref)))
            if tamper is not None:
                tamper(c)
            out["nh"] = c.probe_stop_not_handed(c._probe_ref)
            out["other"] = c.probe_stop_not_handed("sa-probe-000000000009")
            out["placed"] = len(ib.placed) - n
            try:
                out["journal"] = _journal(c)
            except ValueError:
                out["journal"] = None
            out["ev"] = c._probe_stop_no_handoff
        finally:
            await c.aclose()
    run(go())
    return out


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_c_positive_pre_transport_refusal_evidence_is_reported_not_handed(tmp_path, how):
    o = _adapter_c(tmp_path, how)
    assert o["placed"] == 0 and o["nh"] is True and o["other"] is False, (o["ev"], o["journal"])
    assert o["ev"]["stage"] == ("lane" if how == "lane" else "sink_before_call")


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_c_a_missing_journal_is_never_proof_of_no_handoff(tmp_path, how):
    def gone(c):
        wil.handed_path(wil.interlock_path(c.orders)).unlink()
    assert _adapter_c(tmp_path, how, gone)["nh"] is False


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_c_an_unreadable_journal_is_never_proof_of_no_handoff(tmp_path, how):
    def garble(c):
        p = wil.handed_path(wil.interlock_path(c.orders))
        p.write_text(p.read_text() + "{not json\n")
    assert _adapter_c(tmp_path, how, garble)["nh"] is False


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_c_an_earlier_possibly_handed_stop_line_is_never_overridden(tmp_path, how):
    from stock_agent.probe_policy import probe_stop_cid

    def possibly(c):
        e = dict(next(x for x in _journal(c) if x["kind"] == "order"))
        e["ref"] = probe_stop_cid(c._probe_ref)
        wil.record_handed(wil.interlock_path(c.orders), e)
    assert _adapter_c(tmp_path, how, possibly)["nh"] is False


_ATT = "0000000000000001"


def _snl(text, **kw):
    """The typed "stop not listed" result (fallback for an older head without the type: a
    plain str subclass with the same fields, so the older head fails on behaviour)."""
    from stock_agent import probe_policy as pp
    cls = getattr(pp, "StopNotListed", None)
    if cls is not None:
        try:
            return cls(text, **kw)
        except TypeError:                   # an older type without mark / epoch: set them after
            base = {k: v for k, v in kw.items() if k in ("ref", "attempt", "gen")}
            o = cls(text, **base)
            for k, v in kw.items():
                setattr(o, k, v)
            return o

    class _Old(str):
        pass
    o = _Old(text)
    for k, v in kw.items():
        setattr(o, k, v)
    return o


def _c_engine(world, tmp_path, monkeypatch, case, *, not_handed=None, upgrade=False, reproof=None,
              dedupe=False, ack=True, proof=None):
    """B4 (risk on 3721d2e (5)): ``dedupe`` models the ONE suppressible case: the adapter's
    attributable non-handoff incident (ref, attempt, generation), a typed StopNotListed
    re-proof on that attempt / generation, and an alert sink that acknowledges delivery
    (``ack``: True, False or "raise"). ``proof`` overrides the re-proof's result."""
    import contextlib

    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    if dedupe:
        not_handed = True if not_handed is None else not_handed
        eng.broker.probe_stop_incident = (lambda ref: {"ref": ref, "attempt": _ATT, "gen": 0}
                                          if eng.broker.probe_stop_not_handed(ref) is True else None)
        calls["proof"] = proof if proof is not None else _snl(
            "0 working SELL order(s) of SPYX, not exactly one own stop", ref=REF, attempt=_ATT, gen=0,
            mark=0, epoch="e0:0")
        sink = eng._alert_fn

        def acking(sev, title, body, key=None):
            sink(sev, title, body, key=key)
            if ack == "raise":
                raise RuntimeError("synthetic alert delivery failure")
            return ack
        eng._alert_fn = acking
    if not_handed is not None:
        eng.broker.probe_stop_not_handed = lambda ref: not_handed
    if case == "lane":
        @contextlib.contextmanager
        def lane(ref, **kw):
            raise BrokerError("guard", "IBKR probe stop: the grant is not bound; not sent")
            yield
        eng.broker.probe_stop_lane = lane
    elif case == "sink":
        eng.broker.probe_grant_rejected = lambda: "the stop sink refused before the transport"
    if upgrade:                              # the durable read-back changes after the first page
        state = {"v": False}
        eng.broker.durable_hold_verified = lambda: state["v"]
        real = eng.alert

        async def alert(sev, title, body, **kw):
            ok = await real(sev, title, body, **kw)
            state["v"] = True
            return ok
        eng.alert = alert
    if reproof is not None:
        monkeypatch.setattr(type(eng), "_verify_probe_stop", reproof)
    try:
        run(eng.run_ibkr_probe(_book))
    except RuntimeError as e:
        calls["escaped"] = str(e)
    return eng, calls, [(t, b) for s, t, b in eng.alerts if s == "critical"]


@pytest.mark.parametrize("case", ["lane", "sink"])
def test_c_2_the_lane_refusal_pages_once_not_again_on_the_re_proof(world, tmp_path, monkeypatch, case):
    """Positive control for the b4_5 negatives, for both causes (lane and sink)."""
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, case, dedupe=True)
    # lane: nothing reaches submit; sink: the submit runs and the sink refuses inside it
    assert calls["held"] and (calls["stop_cids"] == [] if case == "lane" else True)
    assert len(crit) == 1, [t for t, _b in crit]


def test_c_2_a_real_durable_read_back_update_still_pages(world, tmp_path, monkeypatch):
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, "lane", upgrade=True, dedupe=True)
    assert len(crit) == 2, [t for t, _b in crit]


def test_c_2_a_later_monitor_recheck_is_not_deduped(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import REF
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, "lane", dedupe=True)
    assert len(crit) == 1, [t for t, _b in crit]
    run(eng._verify_probe_stop("SPYX", REF))
    assert len([a for a in eng.alerts if a[0] == "critical"]) == 2


def _b4_5_proof(kind):
    from tests.test_ibkr_probe_lifecycle import REF
    same = dict(mark=0, epoch="e0:0")
    return {"other_attempt": _snl("0 listed", ref=REF, attempt="0000000000000002", gen=0, **same),
            "new_generation": _snl("0 listed", ref=REF, attempt=_ATT, gen=1, **same),
            "other_ref": _snl("0 listed", ref="sa-probe-000000000009", attempt=_ATT, gen=0, **same),
            # B5 (risk on B4 (2)): a changed coverage epoch or event mark on the proof, or none
            "other_epoch": _snl("0 listed", ref=REF, attempt=_ATT, gen=0, mark=0, epoch="e1:0"),
            "other_mark": _snl("0 listed", ref=REF, attempt=_ATT, gen=0, mark=1, epoch="e0:0"),
            "no_mark_or_epoch": _snl("0 listed", ref=REF, attempt=_ATT, gen=0),
            "untyped": "0 working SELL order(s) of SPYX, not exactly one own stop",
            "another_cause": "the stop price 26.5 is not the recorded 27.0"}[kind]


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("kind", ["other_attempt", "new_generation", "other_ref", "untyped", "another_cause",
                                  "other_epoch", "other_mark", "no_mark_or_epoch"])
def test_b4_5_a_re_proof_failure_that_is_not_the_same_typed_incident_still_pages(world, tmp_path, monkeypatch,
                                                                                kind, case):
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, case, dedupe=True, proof=_b4_5_proof(kind))
    assert len(crit) == 2, (kind, [t for t, _b in crit])


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("ack", [False, None, "raise"])
def test_b4_5_an_unacknowledged_first_page_stores_nothing_and_the_re_proof_pages(world, tmp_path, monkeypatch,
                                                                                 ack, case):
    """Risk ruling on B4 (b): None (the production Scheduler._alert contract) is "no
    acknowledgement": the re-proof pages again; production never dedupes without delivery
    evidence."""
    from tests.test_ibkr_probe_lifecycle import REF
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, case, dedupe=True, ack=ack)
    assert len(crit) == 2, (ack, [t for t, _b in crit])
    assert REF not in eng.__dict__.get("_probe_incident_paged", {})


def test_b4_5_a_not_attributable_refusal_is_never_deduped(world, tmp_path, monkeypatch):
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, "lane", dedupe=True, not_handed=False)
    assert len(crit) == 2, [t for t, _b in crit]


def test_b4_5_alert_reports_acknowledged_delivery_only(world, tmp_path, monkeypatch):
    from tests.test_ibkr_hold_all_writes import _engine
    eng, _calls = _engine(world, tmp_path, monkeypatch)
    for ret, want in ((True, True), (None, False), (False, False), (1, False)):
        eng._alert_fn = lambda *a, _r=ret, **k: _r
        assert run(eng.alert("critical", "t", "b")) is want, ret

    def boom(*a, **k):
        raise RuntimeError("synthetic")
    eng._alert_fn = boom
    assert run(eng.alert("critical", "t", "b")) is False


@pytest.mark.parametrize("mode", ["raises", "never_runs"])
def test_c_3_a_sink_refusal_pages_without_any_re_proof(world, tmp_path, monkeypatch, mode):
    async def boom(self, *a, **kw):
        raise RuntimeError("re-proof interrupted")

    async def never(self, *a, **kw):
        return False
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, "sink", reproof=boom if mode == "raises" else never)
    assert calls["held"], "no hold on the sink refusal"
    assert any("stop refused" in t for t, _b in crit), [t for t, _b in crit]


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("nh,want", [(True, "The bot did not hand a protective stop to the broker connection."),
                                     (False, "the bot's stop proof did not pass."),
                                     (1, "the bot's stop proof did not pass.")])
def test_c_the_not_handed_observed_entry_is_gated_on_strict_evidence(world, tmp_path, monkeypatch, case, nh, want):
    from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT, PROBE_STOP_UNVERIFIED
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, case, not_handed=nh)
    assert crit
    for _t, b in crit:
        assert want in b, b
        assert PROBE_STOP_UNVERIFIED in b or b.startswith(LATCH_UNVERIFIED_TEXT), b
    assert calls["held"] and calls["stop_cids"] == ([] if case == "lane" else calls["stop_cids"])
    other = "The bot did not hand" if want.startswith("the bot's") else "the bot's stop proof did not pass"
    assert all(other not in b for _t, b in crit)


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("nh", [True, False])
def test_c_the_handoff_fact_is_in_the_audit_record(world, tmp_path, monkeypatch, case, nh):
    from tests.test_ibkr_probe_lifecycle import REF
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, case, not_handed=nh)
    rec = eng.ledger.store.kv_get(eng.PROBE_GRANT_KEY + REF + ".handoff")
    assert rec and rec["stop_handoff"].startswith("not handed" if nh else "unknown"), rec
    if case == "sink":
        rj = eng.ledger.store.kv_get(eng.PROBE_GRANT_KEY + REF + ".rejected")
        assert rj and rj["stop_handoff"] == rec["stop_handoff"], rj


@pytest.mark.parametrize("tamper", [None, "possibly", "missing"])
def test_c_the_real_socket_sink_refusal_records_no_handoff_only_when_durable(tmp_path, tamper):
    """The exact-frame wire fence (real SDK): the probe's one stop refused at the sink is
    recorded durably as not handed; only that line plus the BUY's own line is proof."""
    from stock_agent.probe_policy import probe_stop_cid
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            ref = "sa-probe-000000000001"
            c._probe_ref, c._probe_sent, c._probe_wire_left, c._probe_budget = ref, True, 1, 1
            path = wil.interlock_path(c.orders)
            # B4 (risk on 3721d2e (6)): a known epoch and the lane opening's attempt, as the
            # fence and probe_stop_lane would carry them (this test calls _send_fenced directly)
            r0 = wil.read_record(path)[0]
            if not r0.get("epoch_id"):
                r1 = wil.cas(path, r0["nonce"], r0["state"], expect=r0["state"], epoch_id="0000000000000001")
                if c._interlock_nonce == r0["nonce"]:
                    c._interlock_nonce = r1["nonce"]
            c._fence_rec = wil.read_record(path)[0]
            c._probe_epoch = c._fence_rec["epoch_id"]      # B6: the epoch the probe BUY's fence bound
            c._probe_stop_attempt = "0000000000000001"
            c._probe_gen = c.session.connection_generation      # the generation the probe went out on
            buy = {"kind": "order", "status": "possibly handed (pre-transport; not confirmed)", "msg": 3,
                   "op": "submit", "ref": ref, "epoch": (c._fence_rec or {}).get("epoch_id"),
                   "gen": c._probe_gen, "pid": os.getpid(), "at": "2026-12-01T15:00:00+00:00"}
            wil.record_handed(path, buy)
            c._probe_buy_row = dict(buy)       # B7: the in-memory copy the fence keeps after the append
            k, o = _rs_k(lib), _rs_o(lib, orderRef=probe_stop_cid(ref))
            with pytest.raises(BrokerError, match="not sent") as ei:
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o), probe_stop=True,
                               sink=lambda: "the probe's fill evidence changed after the stop grant")
            assert t.frames == [], str(ei.value)
            assert "fill evidence changed" in str(ei.value), str(ei.value)
            sr = [e for e in _journal(c) if e["kind"] == "sink_refused"]
            assert sr and sr[0]["ref"] == probe_stop_cid(ref) and "before the transport" in sr[0]["handoff"]
            if tamper == "possibly":
                wil.record_handed(path, dict(buy, ref=probe_stop_cid(ref)))
            elif tamper == "missing":
                wil.handed_path(path).unlink()
            assert c.probe_stop_not_handed(ref) is (tamper is None)
        finally:
            await _rs_close(c, rc)
    run(go())
