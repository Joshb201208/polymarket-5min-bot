"""B4: Risk's block on 3721d2e (7 items) and the lead's rulings on it (synthetic only).

(1) the retry publication vs close: prepare outside, the replace under the SAME
    publication gate close uses AND the flock; close request vs close transition; no
    attempt by close; no late upgrade; close cannot hang on a foreign flock.
(2) the handed journal's directory is fsynced after EVERY append.
(3) the probe stop's sink re-runs the exact grant match as its final leaf step.
(4) a working stop is proven only as the exact probe stop identity.
(6) "not handed" needs a known epoch / generation / attempt, a matching durable witness
    and a complete, schema-valid journal.
(7) one receipt on the post-probe loss path; every write-interlock page once the probe
    was consumed (in memory or durably) is read-back qualified.
(5) is in tests/test_ibkr_b3.py (test_b4_5_*, test_c_2_*: the engine incident fixtures).
"""

from __future__ import annotations

import pytest

from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401


def _close_request(c):
    """The close REQUEST (fallback for an older head without the method: the same flag, so
    the older head fails on behaviour, not on a missing attribute)."""
    f = getattr(c, "_request_close", None)
    if callable(f):
        f()
    else:
        c._closing = True


def _aw(path):
    rec = wil.read_record(path)[0]
    return bool(rec and rec.get("all_writes"))


# ------------------------------------------------------------- (1) publication vs close

def test_b4_1_a_close_request_during_the_prepare_fsync_publishes_nothing(tmp_path, monkeypatch):
    """Worker passed its admission check -> close request (inside the temp fsync, before
    the gate) -> worker reaches the gate: no replace."""
    import threading

    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        assert c._latch_durable is False
        release.set()
        proc.join(20)
        real_fsync, real_replace = cl.wil.os.fsync, cl.wil.os.replace
        pub = []

        def fsync(fd):
            if threading.current_thread().name == "b4-worker" and "req" not in seen:
                seen["req"] = True
                _close_request(c)
            return real_fsync(fd)

        def replace(src, dst, *a, **k):
            if threading.current_thread().name == "b4-worker" and str(dst) == str(path):
                pub.append(dst)
            return real_replace(src, dst, *a, **k)
        monkeypatch.setattr(cl.wil.os, "fsync", fsync)
        monkeypatch.setattr(cl.wil.os, "replace", replace)
        th = threading.Thread(target=c._retry_durable_hold, name="b4-worker", daemon=True)
        th.start()
        th.join(10)
        monkeypatch.setattr(cl.wil.os, "fsync", real_fsync)
        monkeypatch.setattr(cl.wil.os, "replace", real_replace)
        seen.update(pub=list(pub), aw=_aw(path), durable=c._latch_durable, alive=th.is_alive())
        await c.aclose()
    _contended_latch(tmp_path, body)
    assert seen.get("req") and not seen["alive"], seen
    assert seen["pub"] == [] and seen["aw"] is False and seen["durable"] is False, seen


def test_b4_1_close_joins_an_admitted_publication_and_never_pins_on_a_gate_timeout(tmp_path, monkeypatch):
    """A worker inside its publication holds the gate longer than any short bound: close
    blocks on the SAME gate until the worker is done (no pin without the join), and the
    joined publication's read-back never upgrades the receipt (close was requested)."""
    import threading
    import time

    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        release.set()
        proc.join(20)
        monkeypatch.setattr(cl.wil, "MUTEX_BOT_S", 0.05)         # any gate wait bound is short
        real_read = cl.wil.read_record
        inside = threading.Event()

        def read_record(p, *a, **k):
            if threading.current_thread().name == "b4-worker" and not inside.is_set():
                inside.set()
                time.sleep(4.0)                                     # inside the publication
                seen["worker_done"] = time.monotonic()
            return real_read(p, *a, **k)
        monkeypatch.setattr(cl.wil, "read_record", read_record)
        th = threading.Thread(target=c._retry_durable_hold, name="b4-worker", daemon=True)
        th.start()
        assert inside.wait(5)
        await c.aclose()
        seen["close_done"] = time.monotonic()
        th.join(10)
        seen.update(alive=th.is_alive(), durable=c._latch_durable)
    _contended_latch(tmp_path, body)
    assert not seen["alive"], seen
    assert seen["close_done"] >= seen["worker_done"], f"close pinned before the worker finished: {seen}"
    assert seen["durable"] is False, seen


def test_b4_1_close_makes_no_attempt_of_its_own(tmp_path):
    """No retry is admitted after close begins, not even by close: with the mutex free at
    close, the all-writes HOLD is still not written by close (it stays UNVERIFIED)."""
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0                                  # no background attempt
        c.hold_all_writes("synthetic proof failure")
        release.set()
        proc.join(20)
        await c.aclose()
        seen.update(aw=_aw(path), durable=c._latch_durable)
        assert c._retry_durable_hold() is False
        seen["aw_late"] = _aw(path)
    _contended_latch(tmp_path, body)
    assert seen == {"aw": False, "durable": False, "aw_late": False}, seen


def test_b4_1_a_read_back_after_the_bound_never_upgrades(tmp_path, monkeypatch):
    import threading

    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        t = {"m": 1000.0}
        c.session._mono = lambda: t["m"]
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        release.set()
        proc.join(20)
        real_replace = cl.wil.os.replace

        def replace(src, dst, *a, **k):
            out = real_replace(src, dst, *a, **k)
            if str(dst) == str(path):
                t["m"] += 31.0                                  # the bound passes after the replace
            return out
        monkeypatch.setattr(cl.wil.os, "replace", replace)
        th = threading.Thread(target=c._retry_durable_hold, name="b4-worker", daemon=True)
        th.start()
        th.join(10)
        seen.update(durable=c._latch_durable, aw=_aw(path))
    _contended_latch(tmp_path, body)
    assert seen["durable"] is False, f"a late read-back upgraded the receipt: {seen}"


def test_b4_1_close_cannot_hang_on_a_worker_blocked_on_a_foreign_flock(tmp_path, monkeypatch):
    """The worker waits on the flock another process holds, INSIDE the gate; its wait is
    bounded by min(MUTEX_BOT_S, time left), so close's blocking gate acquire terminates."""
    import threading
    import time

    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        monkeypatch.setattr(cl.wil, "MUTEX_BOT_S", 0.5)
        th = threading.Thread(target=c._retry_durable_hold, name="b4-worker", daemon=True)
        th.start()
        end = time.monotonic() + 5
        while not c._retry_gate.locked() and th.is_alive() and time.monotonic() < end:
            time.sleep(0.005)
        seen["worker_in_gate"] = c._retry_gate.locked()
        t0 = time.monotonic()
        await c.aclose()                                        # the foreign flock is still held
        seen["close_s"] = time.monotonic() - t0
        seen["gate_free"] = not c._retry_gate.locked()      # joined: the worker left the gate
        th.join(2)                                              # its finally (temp discard) only
        seen.update(alive=th.is_alive(), aw=_aw(path))
    _contended_latch(tmp_path, body)
    assert seen["worker_in_gate"], seen
    assert seen["close_s"] < 3.0 and seen["gate_free"] and not seen["alive"] and seen["aw"] is False, seen


# ------------------------------------------------------------- (2) journal dir fsync

def test_b4_2_a_name_left_by_a_failed_first_dir_fsync_is_dir_synced_on_the_next_append(tmp_path, monkeypatch):
    import os
    import stat

    p = tmp_path / "orders.db.write-interlock"
    real = os.fsync
    state = {"fail_dir": True, "synced": []}

    def spy(fd):
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        state["synced"].append(kind)
        if kind == "dir" and state["fail_dir"]:
            raise OSError("synthetic dir fsync failure")
        return real(fd)
    monkeypatch.setattr(os, "fsync", spy)
    with pytest.raises(OSError):
        wil.record_handed(p, {"kind": "order", "ref": "sa-0001"})
    assert wil.handed_path(p).exists()                          # the name remains
    state["synced"].clear()
    with pytest.raises(OSError):                                # still failing: the append refuses
        wil.record_handed(p, {"kind": "order", "ref": "sa-0002"})
    assert state["synced"] == ["file", "dir"], state["synced"]
    state["fail_dir"], state["synced"] = False, []
    wil.record_handed(p, {"kind": "order", "ref": "sa-0003"})
    assert state["synced"] == ["file", "dir"], state["synced"]


def test_b4_2_the_fence_sends_nothing_when_the_journal_dir_fsync_fails(tmp_path, monkeypatch):
    """At the sink: a journal append whose directory fsync fails = not recorded = not sent."""
    import os
    import stat

    from tests.test_ibkr_hold_all_writes import _inflight, _probe, _wire

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            path = wil.interlock_path(c.orders)
            wil.record_handed(path, {"kind": "order", "ref": "sa-0000"})    # the journal exists
            c._probe_sent = False                                          # an ordinary write
            c._all_writes_latch = c._post_probe_hold = c._interlock_hold = None
            real = os.fsync

            def spy(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError("synthetic dir fsync failure")
                return real(fd)
            monkeypatch.setattr(os, "fsync", spy)
            monkeypatch.setattr(c, "_fence_why", lambda **k: (None, False))
            sent, send = _wire(c)
            frm = b"\x00\x00\x00\x0533\x00x\x00"
            _inflight(c, frm, msg=3)
            from stock_agent.ibkr import wire_fence
            monkeypatch.setattr(wire_fence, "classify", lambda m: ("order", 3))
            c._wire_fence(frm, send)
            assert sent == [], "bytes left after a failed journal directory fsync"
        finally:
            monkeypatch.undo()
            await c.aclose()
    run(go())


# ------------------------------------------------------------- (3) stop sink final

@pytest.mark.parametrize("change", ["contradicting_event", "generation"])
def test_b4_3_the_stop_sink_re_runs_the_exact_grant_match_as_its_final_step(tmp_path, change):
    from stock_agent.probe_policy import probe_stop_cid
    from tests.test_ibkr_b2_grant import _binding
    from tests.test_ibkr_b3 import _contradicting_event
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ev, b = _binding(c)
            with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                sink = c._probe_stop_sink(probe_stop_cid(c._probe_ref))
                assert sink() is None                         # the early check passes
                if change == "contradicting_event":
                    _contradicting_event(c._probe_trade)
                else:
                    c.session.connection_generation += 1
                fin = getattr(sink, "final", None)
                assert fin is not None, "the stop sink has no final leaf step"
                why = fin()
                assert why, "the final leaf step admitted a changed grant"
                assert c._probe_stop_grant is None and c._probe_grant_rejected
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------------- (4) exact working identity

@pytest.mark.parametrize("tamper", ["other_order_id", "no_bound_probe_ref"])
def test_b4_4_a_working_stop_is_proven_only_as_the_exact_probe_stop(tmp_path, tamper):
    from types import SimpleNamespace

    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        try:
            s = await _stop(c)
            assert await c.verify_probe_stop("SPYX", 27) is None       # the exact stop: proven
            if tamper == "other_order_id":
                c._probe_stop_trade = SimpleNamespace(order=SimpleNamespace(orderId=int(s.order.orderId) + 1))
            else:
                # no in-memory ref AND no durable one-share probe BUY record for the stop's ref
                base = c._probe_ref
                real = c.orders.lookup
                c.orders.lookup = lambda r, _b=base, _real=real: None if r == _b else _real(r)
                c._probe_ref = None
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None, f"a working stop was proven without the exact probe identity ({tamper})"
        finally:
            await c.aclose()
    run(go())



def test_b4_4_after_a_restart_without_a_bound_probe_ref_the_stop_is_never_proven(tmp_path):
    """Risk ruling on B4 (a): restart, probe ref None, a "-ps" stop whose base has a
    one-share reservation listed -> not proven, held (no suffix / reservation fallback)."""
    from stock_agent.probe_policy import probe_stop_cid
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        try:
            s = await _stop(c)
            base = c._probe_ref
            assert await c.verify_probe_stop("SPYX", 27) is None       # the exact stop, in-process
            assert s.order.orderRef == probe_stop_cid(base) and s.order.orderRef.endswith("-ps")
            rec = c.orders.lookup(base)
            assert rec is not None and float(rec.qty) == 1.0             # the one-share base reservation
            c._probe_ref, c._probe_stop_trade = None, None              # a restart: no bound ref
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and "not proven" in why, why
        finally:
            await c.aclose()
    run(go())

# ------------------------------------------------------------- (6) no-handoff reader

def _witness_rows(c):
    return [e for e in wil.read_handed(wil.interlock_path(c.orders))[0]
            if e.get("kind") in ("lane_refused", "sink_refused")]


def _rewrite_journal(c, fn):
    import json
    p = wil.handed_path(wil.interlock_path(c.orders))
    rows = [json.loads(ln) for ln in p.read_text().splitlines()]
    p.write_text("".join(json.dumps(r) + "\n" for r in fn(rows)))


def _other_attempt(c):
    def fn(rows):
        for r in rows:
            if r.get("kind") in ("lane_refused", "sink_refused"):
                r["attempt"] = "0000000000000002"
        return rows
    _rewrite_journal(c, fn)


def _schema_invalid(c):
    ep = c._probe_stop_no_handoff.get("epoch") or (c._fence_rec or {}).get("epoch_id")
    wil.record_handed(wil.interlock_path(c.orders), {"kind": "order", "msg": "1", "op": "submit", "ref": c._probe_ref,
                                                     "epoch": ep, "gen": 1, "pid": 1, "at": "x"})


def _unknown_kind(c):
    wil.record_handed(wil.interlock_path(c.orders), {"kind": "mystery", "msg": 1, "op": "submit", "ref": "x",
                                                     "gen": 1, "pid": 1, "at": "x"})


def _no_epoch_order(c):
    wil.record_handed(wil.interlock_path(c.orders), {"kind": "order", "msg": 1, "op": "submit", "ref": c._probe_ref,
                                                     "gen": 1, "pid": 1, "at": "x"})


def _evidence_without_epoch(c):
    c._probe_stop_no_handoff = {**c._probe_stop_no_handoff, "epoch": None}


def _no_witness(c):
    _rewrite_journal(c, lambda rows: [r for r in rows if r.get("kind") not in ("lane_refused", "sink_refused")])


@pytest.mark.parametrize("how", ["lane", "sink"])
@pytest.mark.parametrize("tamper", [_other_attempt, _schema_invalid, _unknown_kind, _no_epoch_order,
                                    _evidence_without_epoch, _no_witness],
                         ids=["other_attempt", "schema_invalid", "unknown_kind", "order_without_epoch",
                              "evidence_without_epoch", "no_witness"])
def test_b4_6_not_handed_needs_a_matching_witness_and_a_complete_valid_journal(tmp_path, how, tamper):
    from tests.test_ibkr_b3 import _adapter_c
    assert _adapter_c(tmp_path, how, tamper)["nh"] is False


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_b4_6_the_witness_row_is_durable_and_bound_to_the_attempt(tmp_path, how):
    from tests.test_ibkr_b3 import _adapter_c
    got = {}

    def keep(c):
        got["rows"] = _witness_rows(c)
        got["att"] = getattr(c, "_probe_stop_attempt", None)
    o = _adapter_c(tmp_path, how, keep)
    assert o["nh"] is True
    rows = got["rows"]
    assert got["att"] and len(rows) == 1, (got, rows)
    assert rows[0].get("attempt") == got["att"] and rows[0]["epoch"] == "0000000000000001", rows


def test_b4_6_another_epoch_s_lines_are_not_this_probe_s(tmp_path):
    from tests.test_ibkr_b3 import _adapter_c

    def foreign(c):
        # B5 (risk on B4 (3)): a well-formed line of ANOTHER epoch (another process): the whole
        # journal is schema-valid and that line is not this probe's
        wil.record_handed(wil.interlock_path(c.orders), {"kind": "order", "msg": 3, "op": "submit",
                                                         "status": "possibly handed (pre-transport; not confirmed)",
                                                         "ref": "sa-0000000000000009", "epoch": "0000000000000009",
                                                         "gen": 1, "pid": 1, "at": "2026-12-01T15:00:00+00:00"})
    assert _adapter_c(tmp_path, "lane", foreign)["nh"] is True


@pytest.mark.parametrize("bad", ["malformed_other_epoch", "bad_timestamp", "unsupported_op", "extra_key"])
def test_b5_3_any_off_schema_line_anywhere_in_the_journal_is_unknown(tmp_path, bad):
    from tests.test_ibkr_b3 import _adapter_c
    row = {"kind": "order", "msg": 3, "op": "submit", "status": "possibly handed (pre-transport; not confirmed)",
           "ref": "sa-0000000000000009", "epoch": "0000000000000009", "gen": 1, "pid": 1,
           "at": "2026-12-01T15:00:00+00:00"}
    row = {"malformed_other_epoch": {k: v for k, v in row.items() if k != "status"} | {"msg": 1, "at": "x"},
           "bad_timestamp": dict(row, at="not a time"), "unsupported_op": dict(row, msg=4),
           "extra_key": dict(row, note="extra")}[bad]
    assert _adapter_c(tmp_path, "lane", lambda c: wil.record_handed(wil.interlock_path(c.orders), row))["nh"] is False


# ------------------------------------------------------------- (7) one read-back-qualified receipt

def _pages(c):
    pages = []
    c.session.alert = lambda *a: pages.append(a)
    c.session._marker_alerted.clear()
    return pages


def _bad_text(body):
    low = body.lower()
    return "act at ibkr directly" in low or "resting stops" in low or "resting stop" in low


@pytest.mark.parametrize("how", ["cas_raises", "unequal_read_back"])
def test_b4_7_the_unverified_loss_path_pages_exactly_the_local_only_receipt(tmp_path, monkeypatch, how):
    from stock_agent import probe_policy as pp
    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            pages = _pages(c)
            if how == "cas_raises":
                def boom(*a, **k):
                    raise OSError("synthetic")
                monkeypatch.setattr(cl.wil, "cas", boom)
            else:
                real = cl.wil.read_record
                monkeypatch.setattr(cl.wil, "read_record",
                                    lambda p, *a, **k: (lambda r: ({**r[0], "nonce": "0" * 16}, None)
                                                        if r[0] else r)(real(p, *a, **k)))
            why = c._post_probe_lost(force="synthetic loss")
            monkeypatch.undo()
            crit = [a for a in pages if a[0] == "critical"]
            assert len(crit) == 1, [a[1] for a in crit]
            assert crit[0][2] == f"{why}. {pp.LATCH_UNVERIFIED_TEXT}", crit[0][2]
            assert not _bad_text(crit[0][2]), crit[0][2]
        finally:
            await c.aclose()
    run(go())


def test_b4_7_the_verified_loss_path_pages_one_explicitly_labelled_receipt(tmp_path):
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            pages = _pages(c)
            c._post_probe_lost(force="synthetic loss")
            crit = [a for a in pages if a[0] == "critical"]
            assert len(crit) == 1, [a[1] for a in crit]
            body = crit[0][2]
            assert "durable HOLD verified by read-back" in body and pp.LATCH_RECEIPT_LABEL in body, body
            assert pp.PROBE_STAFFED_TEXT in body and not _bad_text(body), body
        finally:
            await c.aclose()
    run(go())


def _call(c, route):
    if route == "hold_after_dispatch":
        c._proof_rec = c._bootstrap_pending = None
        c._hold_after_dispatch("synthetic interrupted proof")
    elif route == "release_held":
        c._interlock_hold, c._interlock_armed, c._interlock_nonce = None, True, "0" * 16
        c._release_held()
    elif route == "admit":
        async def boom(rec):
            raise RuntimeError("synthetic admission failure")
        c._admission_check = boom
        c._bootstrap_pending = {"nonce": "0" * 16, "state": wil.CLEARED}
        c._proof_marked = c._proof_dispatched = False
        c._proof_rec = None
        return c._admit()
    elif route == "transport_failure":
        c._bootstrap_pending = {"nonce": "0" * 16, "state": wil.CLEARED}
        c._proof_marked, c._proof_rec = True, None
        return c._admission_transport_failure()
    return None


@pytest.mark.parametrize("route", ["hold_after_dispatch", "release_held", "admit", "transport_failure"])
@pytest.mark.parametrize("verified", [False, True])
def test_b4_7_every_write_interlock_page_after_the_probe_is_read_back_qualified(tmp_path, route, verified):
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            if verified:
                c.hold_all_writes("synthetic proof failure")
                assert c.durable_hold_verified() is True
            pages = _pages(c)
            co = _call(c, route)
            if co is not None:
                await co
            wi = [a for a in pages if a[1] == "IBKR order writes held: write interlock"]
            assert len(wi) == 1, [a[1] for a in pages]
            body = wi[0][2]
            assert not _bad_text(body), body
            if verified:
                assert "durable HOLD verified by read-back" in body and pp.LATCH_RECEIPT_LABEL in body, body
            else:
                assert body.endswith(". " + pp.LATCH_UNVERIFIED_TEXT), body
        finally:
            await c.aclose()
    run(go())


def test_b4_7_the_post_probe_restart_page_uses_the_local_only_receipt(tmp_path):
    """After a restart the in-memory probe flags are gone; the durable post-probe record is
    the evidence. This process has no own read-back: local-only text."""
    from stock_agent import probe_policy as pp
    from stock_agent.ibkr.client import IbkrClient
    from tests.test_ibkr_equity import skip_clock
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        await c.aclose()                                  # closes HELD post_probe
        assert wil.read_record(wil.interlock_path(c.orders))[0].get("post_probe")
        c2 = IbkrClient(ib=ib, settings=c.settings, order_store=c.orders, fill_journal=c.fills, poll_s=0.01,
                        clock=lambda: ib.now)
        skip_clock(c2)
        pages = []
        c2.session.alert = lambda *a: pages.append(a)
        try:
            await c2.connect()
            assert not c2._probe_sent and c2._all_writes_latch is None
            wi = [a for a in pages if a[1] == "IBKR order writes held: write interlock"]
            assert len(wi) == 1, [a[1] for a in pages]
            body = wi[0][2]
            assert not _bad_text(body) and body.endswith(". " + pp.LATCH_UNVERIFIED_TEXT), body
        finally:
            await c2.aclose()
    run(go())


def test_b4_7_unreadable_probe_evidence_takes_the_local_only_text(tmp_path):
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            c._probe_sent, c._post_probe_hold, c._all_writes_latch = False, None, None
            wil.interlock_path(c.orders).write_text("{garbled")
            pages = _pages(c)
            c._page_interlock("synthetic hold")
            body = pages[-1][2]
            assert body == "synthetic hold. " + pp.LATCH_UNVERIFIED_TEXT, body
        finally:
            c._interlock_armed = False
            await c.aclose()
    run(go())



def test_b4_1_close_joins_a_dispatched_worker_that_has_not_reached_the_gate(tmp_path, monkeypatch):
    """Risk on B4: a retry worker DISPATCHED before close but delayed before the gate is
    actually joined: close returns only after it finished, and it publishes nothing."""
    import asyncio
    import threading

    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_b3 import _contended_latch
    seen = {}

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        assert c._latch_durable is False
        if c._latch_retry_task is not None:
            c._latch_retry_task.cancel()
            await asyncio.sleep(0)
        release.set()
        proc.join(20)
        main = threading.main_thread()
        entered, go_on = threading.Event(), threading.Event()
        real_mono, real_replace = c.session._mono, cl.wil.os.replace
        pub = []

        def mono():
            th = threading.current_thread()
            if th is not main and not entered.is_set():
                seen["worker"] = th
                entered.set()
                go_on.wait(10)                   # delayed BEFORE the publication gate
            return real_mono()

        def replace(src, dst, *a, **k):
            if threading.current_thread() is not main and str(dst) == str(path):
                pub.append(dst)
            return real_replace(src, dst, *a, **k)
        c.session._mono = mono
        monkeypatch.setattr(cl.wil.os, "replace", replace)
        c.LATCH_RETRY_S = 0.01
        c._latch_retry_task = None
        c._schedule_durable_hold_retry()
        assert await asyncio.to_thread(entered.wait, 10)
        threading.Timer(1.0, go_on.set).start()
        await c.aclose()
        seen["alive_at_close_return"] = seen["worker"].is_alive()
        go_on.set()
        seen["worker"].join(10)
        monkeypatch.setattr(cl.wil.os, "replace", real_replace)
        seen.update(pub=list(pub), aw=_aw(path), durable=c._latch_durable)
    _contended_latch(tmp_path, body)
    assert seen["alive_at_close_return"] is False, seen
    assert seen["pub"] == [] and seen["aw"] is False and seen["durable"] is False, seen

# ------------------------------------------------------------- security S-B3-1a..d (page safety)

_LEAK = "at /srv/private/data/orders.db orderId 4321 permId 98765 acct DU0000001 balance $1,000.00"
_LEAK_TOKENS = ("/srv/private", "orderId 4321", "4321", "98765", "DU0000001", "1,000")


def _clean(text, tokens=_LEAK_TOKENS):
    return [t for t in tokens if t in str(text or "")]


def _held_record(path, why, state=wil.HELD, **kw):
    rec = wil.read_record(path)[0]
    return wil.cas(path, rec["nonce"], state, expect=rec["state"], why=why, prior=rec["state"], **kw)


async def _restart(ib, c):
    from stock_agent.ibkr.client import IbkrClient
    from tests.test_ibkr_equity import skip_clock
    c2 = IbkrClient(ib=ib, settings=c.settings, order_store=c.orders, fill_journal=c.fills, poll_s=0.01,
                    clock=lambda: ib.now)
    skip_clock(c2)
    pages = []
    c2.session.alert = lambda *a: pages.append(a)
    await c2.connect()
    return c2, pages


@pytest.mark.parametrize("post_probe", [False, True], ids=["pre_probe", "post_probe"])
def test_sb3_1a_a_restart_pages_a_disk_sourced_hold_reason_page_safe(tmp_path, post_probe):
    """The record's stored hold reason (raw on disk) reaches _interlock_hold and the
    write-interlock page on the next connect only through the page filter. Pre-probe: a
    FAULT record (read_state carries its stored ``why``); post-probe: a HELD post_probe
    record (its ``why`` is in the durable post-probe hold)."""
    from tests.test_ibkr_hold_all_writes import _probe
    from tests.test_ibkr_probe_send import _armed

    async def go():
        ib, c = await (_probe(tmp_path) if post_probe else _armed(tmp_path))
        await c.aclose()
        _held_record(wil.interlock_path(c.orders), f"synthetic operator hold {_LEAK}",
                     **({"post_probe": True} if post_probe else {"state": wil.FAULT}))
        c2, pages = await _restart(ib, c)
        try:
            wi = [a for a in pages if a[1] == "IBKR order writes held: write interlock"]
            assert wi, [a[1] for a in pages]
            for a in wi:
                assert not _clean(a[2]), (_clean(a[2]), a[2])
            assert not _clean(c2._interlock_hold), c2._interlock_hold
            assert not _clean(c2._post_probe_hold), c2._post_probe_hold
            assert not _clean(c2._release_held()), c2._release_held()
        finally:
            await c2.aclose()
    run(go())


def test_sb3_1a_the_admission_transport_failure_scrubs_the_session_reason(tmp_path):
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            pages = _pages(c)
            c.session.status_reason = f"synthetic refusal {_LEAK}"
            await _call(c, "transport_failure")
            wi = [a for a in pages if a[1] == "IBKR order writes held: write interlock"]
            assert len(wi) == 1, [a[1] for a in pages]
            assert not _clean(wi[0][2]), wi[0][2]
            assert not _clean(c._interlock_hold), c._interlock_hold
            assert not _clean(wil.read_state(wil.interlock_path(c.orders))[1])
        finally:
            await c.aclose()
    run(go())


def test_sb3_1a_page_interlock_scrubs_the_reason_but_never_truncates_the_template(tmp_path):
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            pages = _pages(c)
            c._page_interlock(f"synthetic hold {_LEAK}; " + "a long controlled reason " * 20)
            body = pages[-1][2]
            assert not _clean(body), body
            assert body.endswith(". " + pp.LATCH_UNVERIFIED_TEXT), body       # the template is whole
            assert "a long controlled reason " * 12 in body, body                # the reason is not cut at 300
        finally:
            await c.aclose()
    run(go())


def test_sb3_1a_an_interlock_fault_record_is_page_safe(tmp_path):
    from tests.test_ibkr_probe_send import _armed

    async def go():
        ib, c = await _armed(tmp_path)
        try:
            path = wil.interlock_path(c.orders)
            assert wil.own_running(path, c._interlock_nonce)
            c._interlock_fault(f"synthetic fault {_LEAK}")
            rec = wil.read_record(path)[0]
            assert rec["state"] == wil.FAULT, rec
            assert not _clean(rec.get("why")), rec.get("why")
            assert not _clean(c._interlock_hold), c._interlock_hold
        finally:
            await c.aclose()
    run(go())


def test_sb3_1b_freeze_entries_pages_and_status_are_page_safe(tmp_path):
    from tests.test_ibkr_probe_send import _armed

    async def go():
        ib, c = await _armed(tmp_path)
        try:
            pages = _pages(c)
            c.freeze_entries("synthetic_freeze", f"synthetic freeze {_LEAK}")
            assert not _clean(c.session.entry_blocks["synthetic_freeze"])
            assert pages and all(not _clean(a[2]) and not _clean(a[1]) for a in pages), pages
            # the durable freeze keeps the key; its stored reason is page-safe too
            stored = wil.read_freezes(wil.freeze_path(c.orders))
            assert "synthetic_freeze" in stored and not _clean(stored["synthetic_freeze"]), stored
        finally:
            await c.aclose()
    run(go())


def test_sb3_1b_the_restart_freeze_reload_pages_are_page_safe(tmp_path):
    from tests.test_ibkr_probe_send import _armed

    async def go():
        ib, c = await _armed(tmp_path)
        fpath = wil.freeze_path(c.orders)
        await c.aclose()
        wil.write_freezes(fpath, {"synthetic_freeze": f"synthetic freeze {_LEAK}"})
        c2, pages = await _restart(ib, c)
        try:
            assert not _clean(c2.session.entry_blocks["synthetic_freeze"])
            fr = [a for a in pages if "durable freeze" in a[1]]
            assert fr and all(not _clean(a[2]) for a in fr), fr
        finally:
            await c2.aclose()
    run(go())


_OP_LEAK = ("pause /srv/private/data/x.db orderId 4321 acct DU0000001 balance $900 and $1,000.00 "
            "and 1,234.50 USD")
_OP_TOKENS = ("/srv/private", "orderId 4321", "DU0000001", "$900", "1,000", "1,234.50")


def _op_fields(rec):
    hold = rec.get("operator_hold") or {}
    return [str(hold.get("by")), str(hold.get("reason")), str(rec.get("why"))]


def test_sb3_1c_the_operator_hold_persists_and_pages_only_scrubbed_text(tmp_path):
    import io

    from stock_agent import ibkr_operator as op

    p = tmp_path / (op.ORDER_DB + ".write-interlock")
    wil.write_state(p, wil.RUNNING, epoch_id="e-0001")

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
    assert op._hold_all_writes(tmp_path, "ops DU0000001 /srv/private/home", _OP_LEAK, Cfg(),
                               lambda c: Alerts(), out) == 0
    rec = wil.read_record(p)[0]
    assert wil.all_writes_held(rec)
    for f in _op_fields(rec):
        assert not _clean(f, _OP_TOKENS), f
    for a in alerts:
        assert not _clean(" ".join(map(str, a)), _OP_TOKENS), a
    assert not _clean(out.getvalue(), _OP_TOKENS), out.getvalue()


def test_sb3_1c_the_interlock_hold_writer_scrubs_by_and_reason_itself(tmp_path):
    p = tmp_path / "orders.db.write-interlock"
    wil.write_state(p, wil.RUNNING, epoch_id="e-0001")
    rec = wil.hold_all_writes(p, by="ops DU0000001", reason=_OP_LEAK)
    for f in _op_fields(rec):
        assert not _clean(f, _OP_TOKENS), f
    assert "[amount]" in rec["operator_hold"]["reason"], rec["operator_hold"]["reason"]


# ---- S-B3-1d: engine alert pages interpolate only _reason_of(e), scrubbed

_EXC_LEAK = "failed at /srv/private/state.db orderId 4321 permId 98765 acct DU0000001"
_EXC_TOKENS = ("/srv/private", "4321", "98765", "DU0000001")


def _eng(world, tmp_path, monkeypatch):
    from tests.exec_helpers import make_engine
    return make_engine(world, tmp_path, monkeypatch)


def _no_leak_pages(eng):
    assert eng.alerts, "no page"
    for a in eng.alerts:
        assert not _clean(a[2], _EXC_TOKENS), a


def _fake_intent(iid="it-0001"):
    from types import SimpleNamespace
    return SimpleNamespace(intent_id=iid, client_order_id="sa-0000000000000001", symbol="SPYX", side="buy",
                           kind="equity", created_at=0, origin="", meta={})


def test_sb3_1d_resume_queue_failure_page_is_scrubbed(world, tmp_path, monkeypatch):
    eng = _eng(world, tmp_path, monkeypatch)

    def boom():
        raise OSError(_EXC_LEAK)
    monkeypatch.setattr(eng.ledger, "mark_submitting_ambiguous", boom)
    run(eng.resume())
    _no_leak_pages(eng)


@pytest.mark.parametrize("where", ["resolve_pending", "resume"])
def test_sb3_1d_unresolved_order_pages_are_scrubbed(world, tmp_path, monkeypatch, where):
    from stock_agent.broker import BrokerError
    eng = _eng(world, tmp_path, monkeypatch)
    monkeypatch.setattr(eng.ledger, "list_intents", lambda *a, **k: [_fake_intent()])
    monkeypatch.setattr(eng.ledger, "mark_submitting_ambiguous", lambda: None)

    async def nothing(*a, **k):
        return False

    async def resolve(it):
        raise BrokerError("network", _EXC_LEAK)
    monkeypatch.setattr(eng, "_resolve", resolve)
    monkeypatch.setattr(eng, "_notify_owner_stock_uncertainty", nothing)
    monkeypatch.setattr(eng, "_bind_recovery_order_ids", nothing)
    run(getattr(eng, where)())
    _no_leak_pages(eng)


def test_sb3_1d_the_order_step_crash_page_is_scrubbed(world, tmp_path, monkeypatch):
    eng = _eng(world, tmp_path, monkeypatch)
    monkeypatch.setattr(eng.ledger, "due_intents", lambda now: [_fake_intent()])

    async def crash(it):
        raise RuntimeError(_EXC_LEAK)

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(eng, "execute_intent", crash)
    monkeypatch.setattr(eng, "_protect_symbol", nothing)
    run(eng.execute_due())
    crash_pages = [a for a in eng.alerts if "crashed" in a[1]]
    assert crash_pages, eng.alerts
    _no_leak_pages(eng)


def test_sb3_1d_the_probe_ledger_failure_page_is_scrubbed(world, tmp_path, monkeypatch):
    from types import SimpleNamespace
    eng = _eng(world, tmp_path, monkeypatch)

    def boom(*a, **k):
        raise OSError(_EXC_LEAK)
    monkeypatch.setattr(eng.ledger, "enqueue_intents", boom)
    req = SimpleNamespace(client_order_id="sa-probe-000000000001", symbol="SPYX", limit_price=30)
    assert run(eng._send_probe(req, {"not_after": None})) is None
    _no_leak_pages(eng)


@pytest.mark.parametrize("known", [True, False], ids=["rejected", "unknown"])
def test_sb3_1d_the_probe_failed_pre_handoff_page_is_scrubbed(world, tmp_path, monkeypatch, known):
    from stock_agent.broker import BrokerError
    eng = _eng(world, tmp_path, monkeypatch)
    monkeypatch.setattr(eng.ledger, "get_intent", lambda iid: None)
    e = BrokerError("rejected" if known else "network", _EXC_LEAK, uncertain=not known)
    run(eng._probe_failed(_fake_intent(), e))
    _no_leak_pages(eng)



def test_sb3_1c_a_dollar_amount_never_reaches_the_latch_record_or_its_page(tmp_path):
    """The bot's all-writes latch reason (record AND page): dollar tokens stripped."""
    from tests.test_ibkr_hold_all_writes import _probe
    toks = ("$900", "$1,000.00", "1,000", "250 USD")

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            pages = _pages(c)
            c.hold_all_writes("synthetic failure: balance $900 cash $1,000.00 net 250 USD")
            rec = wil.read_record(wil.interlock_path(c.orders))[0]
            for f in _op_fields(rec) + [c._all_writes_latch]:
                assert not _clean(f, toks), f
            assert pages and all(not _clean(a[2], toks) for a in pages), pages
        finally:
            await c.aclose()
    run(go())


def test_sb3_1b_a_freeze_from_raw_broker_error_text_is_stored_and_paged_clean(tmp_path):
    from tests.test_ibkr_probe_send import _armed
    toks = ("/srv/private", "orderId 4321", "DU0000001", "$900")

    async def go():
        ib, c = await _armed(tmp_path)
        try:
            pages = _pages(c)
            c.freeze_entries("probe_stop", "BrokerError: rejected orderId 4321 for DU0000001 at "
                                           "/srv/private/x.db (cost $900)")
            stored = wil.read_freezes(wil.freeze_path(c.orders))["probe_stop"]
            for f in (stored, c.session.entry_blocks["probe_stop"], *[a[2] for a in pages]):
                assert not _clean(f, toks), f
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("how", ["filter_empties_both", "blank_by"])
def test_sb3_1c_a_field_the_filter_empties_is_never_blank(tmp_path, monkeypatch, how):
    """Security on B4 (accept strip): if stripping leaves --by or --reason blank, the
    record, the page and the command output carry "[redacted]", never an empty field."""
    import io
    import json

    from stock_agent import ibkr_operator as op
    from stock_agent import logging_setup as ls

    p = tmp_path / (op.ORDER_DB + ".write-interlock")
    wil.write_state(p, wil.RUNNING, epoch_id="e-0001")

    class Cfg:
        DATA_DIR = str(tmp_path)
        BROKER = "ibkr"
    alerts = []

    class Alerts:
        def alert(self, *a, **k):
            alerts.append(a)

        async def flush(self):
            pass
    if how == "filter_empties_both":
        monkeypatch.setattr(ls, "page_safe_text", lambda text, limit=300: "", raising=False)
        by, reason = "ops", "pause"
    else:
        by, reason = "   ", "pause"
    out = io.StringIO()
    assert op._hold_all_writes(tmp_path, by, reason, Cfg(), lambda c: Alerts(), out) == 0
    monkeypatch.undo()
    hold = wil.read_record(p)[0]["operator_hold"]
    assert hold["by"] == "[redacted]", hold
    if how == "filter_empties_both":
        assert hold["reason"] == "[redacted]", hold
        assert wil.read_record(p)[0]["why"].endswith(": [redacted]")
    assert alerts and "([redacted])" in alerts[0][2] + alerts[0][1], alerts
    assert "()" not in alerts[0][2] and "()" not in alerts[0][1], alerts
    json.loads(out.getvalue())
    assert '"by": ""' not in out.getvalue() and '"reason": ""' not in out.getvalue(), out.getvalue()


# ---- replay flag F-q2 (risk rulings 1-2, item 7): no absence / repair claim on the Stage 1 path

_ABSENCE = ("not in place", "could not be placed", "re-placed", "no stop at the broker",
            "once writes are allowed", "changes are made")


def _stage1_engine(world, tmp_path, monkeypatch):
    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import _book
    eng, calls = _engine(world, tmp_path, monkeypatch)
    run(eng.run_ibkr_probe(_book))
    calls["stop_cids"].clear()
    eng.alerts.clear()
    n_held = len(calls["held"])
    return eng, calls, n_held


def _strict_only(eng):
    from stock_agent import probe_policy as pp
    crit = [(t, b) for s, t, b in eng.alerts if s == "critical"]
    assert crit, eng.alerts
    for _s, t, b in eng.alerts:
        low = (t + " " + b).lower()
        assert not any(x in low for x in _ABSENCE), (t, b)
    assert any(pp.PROBE_STOP_UNVERIFIED in b or b.startswith(pp.LATCH_UNVERIFIED_TEXT) for _t, b in crit), crit
    return crit


@pytest.mark.parametrize("path", ["protect_symbol", "ensure_protection"])
def test_fq2_a_stage1_protect_failure_pages_the_strict_body_and_still_latches(world, tmp_path, monkeypatch, path):
    """The stop may still exist (e.g. PendingSubmit): the generic "stop not in place /
    could not be placed" page must not be used; the latch and the page still happen."""
    from stock_agent.broker import BrokerError
    eng, calls, n_held = _stage1_engine(world, tmp_path, monkeypatch)

    async def boom(*a, **k):
        raise BrokerError("timeout", "the stop is PendingSubmit; not acknowledged", uncertain=True)
    monkeypatch.setattr(eng, "_protect_position", boom)
    run(eng._protect_symbol("SPYX") if path == "protect_symbol" else eng.ensure_protection())
    _strict_only(eng)
    assert len(calls["held"]) > n_held, "no latch on the Stage 1 protect failure"
    assert calls["stop_cids"] == []


def test_fq2_b_stage1_verify_protection_never_repairs_or_promises_a_repair(world, tmp_path, monkeypatch):
    eng, calls, n_held = _stage1_engine(world, tmp_path, monkeypatch)
    for o in list(world.alpaca.open_orders("SPYX")):
        world.alpaca._cancel(o)                                   # the stop is not listed

    async def verify(exps):
        return []
    eng.broker.verify_stops = verify
    run(eng.verify_protection())
    assert calls["stop_cids"] == [], "an automatic re-place in Stage 1"
    _strict_only(eng)
    assert len(calls["held"]) > n_held


def test_fq2_c_stage1_read_only_notice_never_promises_changes_later(world, tmp_path, monkeypatch):
    from stock_agent.execution import ProtectionReport
    eng, calls, n_held = _stage1_engine(world, tmp_path, monkeypatch)
    rep = ProtectionReport()
    rep.needs_write.append("SPYX")
    run(eng._read_only_protection_notice(rep))
    _strict_only(eng)


# ---- risk item 5 (lead 3:41 PM): probe-path incident-page dedupe = the same outward incident only

_FQ_ATT = "a0000000000000001"


def _dedupe_engine(world, tmp_path, monkeypatch, path):
    from stock_agent.broker import BrokerError
    eng, calls, _n = _stage1_engine(world, tmp_path, monkeypatch)
    st = {"gen": 0, "ack": True, "durable": True, "mark": 1}
    eng.broker.probe_page_identity = lambda ref: {"ref": ref, "attempt": _FQ_ATT, "gen": st["gen"],
                                                  "epoch": f"n0000:{st['gen']}"}
    eng.broker.durable_hold_verified = lambda: st["durable"]
    eng.broker.probe_event_mark = lambda: st["mark"]
    orig = eng._alert_fn

    def alert(sev, title, body, key=None):
        orig(sev, title, body, key=key)
        if st["ack"] == "raise":
            raise RuntimeError("sink down")
        return st["ack"]
    eng._alert_fn = alert

    async def boom(*a, **k):
        raise BrokerError("timeout", "the stop is PendingSubmit; not acknowledged", uncertain=True)
    monkeypatch.setattr(eng, "_protect_position", boom)

    def fire(cause="order"):
        if path == "write_refused":
            from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED
            run(eng._probe_write_refused("SPYX", cause, PROBE_STOP_UNVERIFIED))
        else:
            run(eng._protect_symbol("SPYX") if cause == "order" else eng.ensure_protection())
    return eng, st, fire


def _incident_pages(eng):
    return [a for a in eng.alerts if a[1] == "SPYX: IBKR probe incident"]


@pytest.mark.parametrize("path", ["write_refused", "protect_symbol"])
@pytest.mark.parametrize("change", ["new_generation", "durable_status_changed", "evidence_mark_changed",
                                    "ack_none", "ack_false", "ack_raises"])
def test_item5_a_probe_incident_pages_again_unless_the_same_acknowledged_incident(world, tmp_path, monkeypatch,
                                                                                    path, change):
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, path)
    if change.startswith("ack_"):
        st["ack"] = {"ack_none": None, "ack_false": False, "ack_raises": "raise"}[change]
    fire()
    assert len(_incident_pages(eng)) == 1
    if change == "new_generation":
        st["gen"] = 1
    elif change == "durable_status_changed":
        st["durable"] = False
    elif change == "evidence_mark_changed":
        st["mark"] = 2
    fire()
    assert len(_incident_pages(eng)) == 2, f"{change}: the second page was suppressed"


@pytest.mark.parametrize("path", ["write_refused", "protect_symbol"])
def test_item5_b_a_changed_typed_cause_pages_again(world, tmp_path, monkeypatch, path):
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, path)
    fire("order")
    fire("cancel")
    assert len(_incident_pages(eng)) == 2


@pytest.mark.parametrize("path", ["write_refused", "protect_symbol"])
def test_item5_c_the_identical_incident_after_a_positive_ack_is_not_repaged(world, tmp_path, monkeypatch, path):
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, path)
    fire()
    fire()
    assert len(_incident_pages(eng)) == 1


def test_item5_d_without_an_identity_every_incident_pages(world, tmp_path, monkeypatch):
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, "write_refused")
    eng.broker.probe_page_identity = lambda ref: {"ref": ref, "attempt": None, "gen": 0, "epoch": "n0000:0"}
    fire()
    fire()
    assert len(_incident_pages(eng)) == 2


def test_item5_e_the_client_page_identity_is_ids_only_and_only_for_its_own_probe(tmp_path):
    from tests.test_ibkr_probe_send import _armed

    async def go():
        _ib, c = await _armed(tmp_path)
        assert c.probe_page_identity("p0000001") is None          # no probe of this process
        c._probe_ref, c._probe_stop_attempt = "p0000001", "0000000000000001"
        got = c.probe_page_identity("p0000001")
        assert set(got) == {"ref", "attempt", "gen", "epoch"}
        assert got["attempt"] == "0000000000000001" and got["gen"] == c.connection_generation
        assert got["epoch"] == c.coverage_epoch()
        assert c.probe_page_identity("p0000002") is None          # another ref
        c.session.connection_generation += 1
        assert c.probe_page_identity("p0000001")["gen"] == got["gen"] + 1
    run(go())


# ---- B5 (risk on B4 a795871 (1)): the close request vs the verified receipt

@pytest.mark.parametrize("at", ["publish_check", "final_check"])
def test_b5_1_a_close_request_racing_the_retry_is_ordered_before_or_after_never_inside(tmp_path, monkeypatch, at):
    """The retry's open check (close flag + bound) passes; a close request is made right
    then (in another thread). The replace / the verified assignment must not land after
    that close request returned: either the request waits for them (ordered after) or
    nothing is published / upgraded (ordered before)."""
    import threading

    from stock_agent.ibkr import client as cl
    from tests.test_ibkr_b3 import _contended_latch
    seen = {"replace_after_close": [], "durable_at_close": None}
    trigger = {"publish_check": 3, "final_check": 4}[at]

    async def body(c, path, release, proc):
        c.LATCH_RETRY_S = 60.0
        c.hold_all_writes("synthetic proof failure")
        assert c._latch_durable is False
        release.set()
        proc.join(20)
        real_open, real_replace = c._latch_retry_open, cl.wil.os.replace
        n = {"calls": 0}
        closed = threading.Event()

        def close_req():
            _close_request(c)
            seen["durable_at_close"] = c._latch_durable
            closed.set()

        def is_open():
            got = real_open()
            if threading.current_thread().name == "b5-worker":
                n["calls"] += 1
                if n["calls"] == trigger:
                    threading.Thread(target=close_req, name="b5-close", daemon=True).start()
                    closed.wait(0.5)                    # the request completes unless it is ordered
            return got

        def replace(src, dst, *a, **k):
            if threading.current_thread().name == "b5-worker" and str(dst) == str(path):
                seen["replace_after_close"].append(closed.is_set())
            return real_replace(src, dst, *a, **k)
        c._latch_retry_open = is_open
        monkeypatch.setattr(cl.wil.os, "replace", replace)
        th = threading.Thread(target=c._retry_durable_hold, name="b5-worker", daemon=True)
        th.start()
        th.join(10)
        assert closed.wait(10)
        monkeypatch.setattr(cl.wil.os, "replace", real_replace)
        seen.update(calls=n["calls"], alive=th.is_alive(), durable=c._latch_durable)
        del c._latch_retry_open
        await c.aclose()
    _contended_latch(tmp_path, body)
    assert not seen["alive"] and seen["calls"] >= trigger, seen
    assert True not in seen["replace_after_close"], f"published after the close request returned: {seen}"
    assert seen["durable"] == seen["durable_at_close"], f"the receipt changed after the close request: {seen}"


# ---- B5 (risk on B4 (2)): the client types "stop not listed" only for a coherent, timely read

def test_b5_2_a_coherent_not_listed_read_is_typed_with_its_pre_read_identity(tmp_path):
    from stock_agent.probe_policy import StopNotListed
    from tests.test_ibkr_probe_stop_proof import _filled_probe

    async def go():
        _ib, c = await _filled_probe(tmp_path)
        gen, mark, epoch = c.connection_generation, c.probe_event_mark(), c.coverage_epoch()
        why = await c._probe_stop_proof("SPYX", 1)
        assert isinstance(why, StopNotListed), repr(why)
        assert (why.gen, getattr(why, "mark", None), getattr(why, "epoch", None)) == (gen, mark, epoch)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("moves", ["event_mark", "generation"])
def test_b5_2_a_not_listed_read_during_which_the_mark_or_generation_moved_is_never_typed(tmp_path, moves):
    from stock_agent.probe_policy import StopNotListed
    from tests.test_ibkr_probe_stop_proof import _filled_probe

    async def go():
        _ib, c = await _filled_probe(tmp_path)
        real = c._refresh_open

        async def refresh(*a, **k):
            got = await real(*a, **k)
            if moves == "event_mark":
                c._pos_unknown += 1                 # an unexplained position change during the read
            else:
                c.session.connection_generation += 1
            return got
        c._refresh_open = refresh
        why = await c._probe_stop_proof("SPYX", 1)
        assert why and not isinstance(why, StopNotListed), repr(why)
        await c.aclose()
    run(go())


def test_b5_2_a_late_not_listed_result_is_an_expired_read_never_typed(tmp_path):
    import asyncio

    from stock_agent.probe_policy import StopNotListed
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        _ib, c = await _filled_probe(tmp_path)
        await _stop(c)
        loop = asyncio.get_running_loop()
        real_time, shift = loop.time, {"s": 0.0}
        loop.time = lambda: real_time() + shift["s"]

        async def late(symbol, want):
            shift["s"] = 3600.0                     # the read completes after the original deadline
            return StopNotListed("0 working SELL order(s), not exactly one own stop", ref=c._probe_ref,
                                 attempt="0000000000000001", gen=c.connection_generation)
        c._probe_stop_proof = late
        try:
            why = await c.verify_probe_stop("SPYX", 27)
        finally:
            loop.time = real_time
        assert why and not isinstance(why, StopNotListed), repr(why)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("change", ["buy_evidence", "event_mark_after_first_page"])
def test_b5_2_a_changed_fact_after_the_acknowledged_first_page_pages_again(world, tmp_path, monkeypatch, case, change):
    """Same ref / attempt / generation / typed cause, but a page fact (the buy evidence) or
    the broker event mark changed after the acknowledged first page: not the same incident."""
    from stock_agent.execution import ExecutionEngine
    from tests.test_ibkr_b3 import _c_engine
    real = ExecutionEngine.alert
    n = {"pages": 0}

    async def alert(self, sev, title, body, key=None):
        ok = await real(self, sev, title, body, key=key)
        if sev == "critical":
            n["pages"] += 1
            if n["pages"] == 1:
                if change == "buy_evidence":
                    def gone(ref):
                        raise RuntimeError("the fill evidence is no longer available")
                    self.broker.probe_fill_evidence = gone
                else:
                    self.broker.probe_event_mark = lambda: 7
        return ok
    monkeypatch.setattr(ExecutionEngine, "alert", alert)
    eng, calls, crit = _c_engine(world, tmp_path, monkeypatch, case, dedupe=True)
    assert len(crit) == 2, (change, [t for t, _b in crit])


def _rewrite_rows(c, pick, change):
    """Rewrite the durable handed-frame journal: ``change`` applied to every row ``pick`` selects."""
    import json
    hp = wil.handed_path(wil.interlock_path(c.orders))
    rows = [json.loads(x) for x in hp.read_text().splitlines() if x.strip()]
    n = 0
    for r in rows:
        if pick(r):
            change(r)
            n += 1
    assert n, rows
    hp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


_WIT = {"stage_other_path": lambda r: r.update(stage="sink" if r["stage"] == "lane" else "lane"),
        "kind_flipped": lambda r: r.update(kind="sink_refused" if r["kind"] == "lane_refused" else "lane_refused"),
        "op_cancel": lambda r: r.update(op="cancel", msg=4),
        "handoff_handed": lambda r: r.update(handoff="handed to the transport")}


@pytest.mark.parametrize("how", ["lane", "sink"])
@pytest.mark.parametrize("tamper", sorted(_WIT))
def test_b5_3_a_tampered_refusal_witness_row_is_unknown_never_not_handed(tmp_path, how, tamper):
    """Risk on B4 (3) / tester: the durable witness row itself must be a coherent genuine
    own-probe refusal (stage, kind, op, msg, handoff all agree); else Unknown."""
    from tests.test_ibkr_b3 import _adapter_c
    out = _adapter_c(tmp_path, how, lambda c: _rewrite_rows(c, lambda r: "stage" in r, _WIT[tamper]))
    assert out["nh"] is False, out


_BUY = {"cancel_row": lambda r: r.update(op="cancel", msg=4),
        "wrong_pid": lambda r: r.update(pid=r["pid"] + 1),
        "wrong_generation": lambda r: r.update(gen=r["gen"] + 1),
        "invalid_timestamp": lambda r: r.update(at="2026-13-45 not a time"),
        "naive_timestamp": lambda r: r.update(at="2026-12-07T15:00:00")}


@pytest.mark.parametrize("how", ["lane", "sink"])
@pytest.mark.parametrize("tamper", sorted(_BUY))
def test_b5_3_only_the_exact_own_probe_buy_line_counts(tmp_path, how, tamper):
    """A same-ref line that is not the exact own probe BUY (a cancel, another pid or
    generation, an invalid timestamp) is never taken as the BUY: Unknown."""
    from tests.test_ibkr_b3 import _adapter_c

    def change(c):
        _rewrite_rows(c, lambda r: r.get("kind") == "order" and r.get("ref") == c._probe_ref, _BUY[tamper])
    out = _adapter_c(tmp_path, how, change)
    assert out["nh"] is False, out


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_b5_3_control_the_untampered_genuine_refusal_is_not_handed(tmp_path, how):
    from tests.test_ibkr_b3 import _adapter_c
    assert _adapter_c(tmp_path, how)["nh"] is True


@pytest.mark.parametrize("why", ["no permId yet (the stop is PendingSubmit)", "not re-read from IBKR on this connection"])
def test_b5_4_stage1_transient_proof_on_the_generic_verifier_latches_the_strict_incident(world, tmp_path,
                                                                                         monkeypatch, why):
    """Risk on B4 (4): in Stage 1 the generic verifier checks the probe lock BEFORE the
    transient-proof branch: "no permId yet" / "not re-read" latches and pages the strict
    incident, never the generic "not yet re-confirmed, next pass" warning."""
    from types import SimpleNamespace
    eng, calls, n_held = _stage1_engine(world, tmp_path, monkeypatch)

    async def verify(exps):
        assert exps, "the probe's stop is listed in this fixture"
        return [SimpleNamespace(protecting=False, reason=why) for _ in exps]
    eng.broker.verify_stops = verify
    run(eng.verify_protection())
    assert calls["stop_cids"] == [], "an automatic re-place in Stage 1"
    assert not any("re-confirmed" in t or "next pass" in b for _s, t, b in eng.alerts), eng.alerts
    _strict_only(eng)
    assert len(calls["held"]) > n_held
