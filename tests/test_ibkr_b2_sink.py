"""B2 on 39a8d78 (risk BLOCK items 1 and 2, lead (A), tester notes on the B2 draft): the
transport write runs inside the write flock; the Stage 1 probe BUY's sink-time admission
(in-memory state, the local file witnesses by identity + digest, the monotonic bound since
the final check); the pacing clock; a contended safety mutex on the probe; the handed-frame
report of the operator hold. Each test fails on 39a8d78 (fail-before) unless it says it is a
control.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
import types
from datetime import timedelta
from pathlib import Path

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401
from tests.test_ibkr_probe_send import _armed, _quote, _send

ROOT = Path(__file__).resolve().parents[1]


def _witness(c, tmp_path, *, owner=None, paths=None):
    c.set_entry_pause(lambda: None)
    c.set_write_admission(lambda: None)
    c.set_sink_witness(owner=owner or types.SimpleNamespace(_shutdown=False), config=types.SimpleNamespace(),
                       paths=paths if paths is not None else (tmp_path / "pause-trading",))


def _in_window(c, act):
    """Run ``act(lane)`` right after the probe's final check passed, before the sink."""
    real = c._probe_socket_check

    def check(lane, ref, gen):
        real(lane, ref, gen)
        act(lane)
    c._probe_socket_check = check


async def _refused(c, ib, match=None):
    with pytest.raises(BrokerError) as ei:
        await _send(c, _quote(ib))
    assert ib.placed == [], "the probe reached the SDK after a sink-time change"
    assert "not sent" in str(ei.value) and c._all_writes_latch is not None
    if match:
        assert match in str(ei.value), str(ei.value)
    return str(ei.value)


def _probe_case(tmp_path, act, *, match=None, witness=True, sent=False):
    async def go():
        ib, c = await _armed(tmp_path)
        try:
            if witness:
                _witness(c, tmp_path)
            _in_window(c, lambda lane: act(c, ib, lane))
            if sent:
                got = await _send(c, _quote(ib))
                assert got["sent"] and len(ib.placed) == 1 and c._all_writes_latch is None
            else:
                await _refused(c, ib, match)
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- (2b) file witnesses by identity

def _marker_file():
    return Path(_MARKER["path"])


def _same_bytes_new_inode(c, ib, lane):
    p = _marker_file()
    data = p.read_bytes()
    tmp = p.with_name("mode.new")
    tmp.write_bytes(data)
    tmp.chmod(0o644)
    os.replace(tmp, p)                                  # equally valid content, a new inode


def _in_place_rewrite(c, ib, lane):
    p = _marker_file()
    st = p.stat()
    p.write_bytes(p.read_bytes())                       # same bytes, same inode
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


def _flip_then_restore(c, ib, lane):
    p = _marker_file()
    good = p.read_bytes()
    p.write_bytes(b"read_only\n")
    p.write_bytes(good)                                 # transiently stopped, restored


def _mtime_bump(c, ib, lane):
    p = _marker_file()
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1))


def _pause_file(c, ib, lane):
    (Path(_MARKER["path"]).parent / "pause-trading").write_text("")


def _status_symlink(c, ib, lane):  # caught only by the sink witness (after the socket gate)
    p = _marker_file().with_name("status")
    real = p.with_name("status.real")
    os.replace(p, real)
    os.symlink(real, p)


@pytest.mark.parametrize("act", [_same_bytes_new_inode, _in_place_rewrite, _flip_then_restore, _mtime_bump,
                                 _pause_file, _status_symlink],
                         ids=["same_bytes_new_inode", "in_place_rewrite", "flip_then_restore", "mtime_bump",
                              "pause_marker", "status_symlink"])
def test_b2_2b_any_marker_or_pause_file_change_after_the_final_check_refuses_and_latches(tmp_path, act):
    _probe_case(tmp_path, act)


def test_b2_2_control_an_unchanged_window_sends_once(tmp_path):
    """Control (passes on 39a8d78 too, with its witness API): nothing changes, one send."""
    _probe_case(tmp_path, lambda c, ib, lane: None, sent=True)


# ------------------------------------------------------- (2c) the monotonic bound

@pytest.mark.parametrize("dt,ok", [(0.49, True), (0.5, True), (0.5001, False), (0.0, False), (-0.01, False),
                                   (float("nan"), False), (float("inf"), False)])
def test_b2_2c_the_sink_re_samples_mono_and_bounds_it_since_the_final_check(tmp_path, dt, ok):
    def act(c, ib, lane):
        t0 = lane["sink_t0"]
        c.session._mono = lambda: t0 + dt               # read fresh AT the sink, not cached
    _probe_case(tmp_path, act, sent=ok, match=None if ok else "since the final check")


def test_b2_2c_the_bound_is_one_constant(tmp_path):
    from stock_agent.ibkr.client import IbkrClient

    assert IbkrClient.PROBE_SINK_MAX_S == 0.5


def test_b2_2c_the_stamp_is_taken_before_the_first_sqlite_backed_check(tmp_path):
    """The final check stamps mono BEFORE the entry pause (ledger block / drawdown / risk
    state) is read: the pause callback sees the stamp already set."""
    async def go():
        ib, c = await _armed(tmp_path)
        try:
            _witness(c, tmp_path)
            seen = {}
            lanes = []
            real = c._probe_socket_check

            def check(lane, ref, gen):
                lanes.append(lane)
                real(lane, ref, gen)
            c._probe_socket_check = check

            def pause():
                if lanes:
                    seen["t0"] = lanes[0].get("sink_t0")
                return None
            c.set_entry_pause(pause)
            got = await _send(c, _quote(ib))
            assert got["sent"] and isinstance(seen.get("t0"), float), seen
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- (2a) in-memory checks at the sink

def _wall_back(c, ib, lane):
    ib.now = ib.now - timedelta(seconds=1)


def _quote_old(c, ib, lane):
    ib.now = ib.now + timedelta(seconds=61)
    lane["not_after"] = ib.now + timedelta(hours=1)


def _gen_bump(c, ib, lane):
    c.session.connection_generation += 1


def _not_after(c, ib, lane):
    lane["not_after"] = ib.now


def _shutdown(c, ib, lane):
    c._sink_witness["owner"]._shutdown = True


def _hold(c, ib, lane):
    wil.hold_all_writes(wil.interlock_path(c.orders), by="operator", reason="pause")
    c._interlock_hold = None          # the in-memory copy is not the witness: the latch read is


@pytest.mark.parametrize("act,match", [(_wall_back, "backwards"), (_quote_old, "quote"), (_gen_bump, "connection"),
                                       (_not_after, "not_after"), (_shutdown, "shutting down")],
                         ids=["wall_backwards", "quote_61s", "generation", "not_after", "shutdown"])
def test_b2_2a_a_state_change_after_the_final_check_refuses_at_the_sink(tmp_path, act, match):
    _probe_case(tmp_path, act, match=match)


def test_b2_2a_no_sink_witness_registered_refuses(tmp_path):
    def act(c, ib, lane):
        c._sink_witness = None
    async def go():
        ib, c = await _armed(tmp_path)
        try:
            c.set_entry_pause(lambda: None)
            c.set_write_admission(lambda: None)
            _in_window(c, lambda lane: act(c, ib, lane))
            await _refused(c, ib, "witness")
        finally:
            await c.aclose()
    run(go())


def test_b2_2a_the_lock_wait_crossing_not_after_refuses(tmp_path):
    """Boundary (lead): the flock is held by another holder while the wall clock passes the
    ticket's not_after; the probe that waited for the lock is refused at the sink."""
    def act(c, ib, lane):
        path = wil.interlock_path(c.orders)
        lane["not_after"] = ib.now + timedelta(milliseconds=100)
        ready = threading.Event()

        def holder():
            with wil.mutex(path, 1.0):
                ready.set()
                time.sleep(0.15)
                ib.now = ib.now + timedelta(milliseconds=150)      # the wall clock passes not_after
        threading.Thread(target=holder, daemon=True).start()
        assert ready.wait(5)
    _probe_case(tmp_path, act, match="not_after")


def test_b2_2_no_await_between_the_final_check_and_the_sink(tmp_path):
    """A callback queued on the loop right after the final check would void the send if
    anything awaited before the sink (it bumps the generation). The probe is sent, and the
    callback ran only after the SDK call returned."""
    order = []

    def act(c, ib, lane):
        def bump():
            order.append(("cb", len(ib.placed)))
            c.session.connection_generation += 1
        asyncio.get_running_loop().call_soon(bump)
    async def go():
        ib, c = await _armed(tmp_path)
        try:
            _witness(c, tmp_path)
            _in_window(c, lambda lane: act(c, ib, lane))
            got = await _send(c, _quote(ib))
            assert got["sent"] and len(ib.placed) == 1
            await asyncio.sleep(0)
            assert order == [("cb", 1)], order
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- the pacing clock (tester on B2)

async def _client_only(tmp_path):
    ib, c = await _armed(tmp_path)
    return ib, c


@pytest.mark.parametrize("how", ["stuck", "backwards", "nan"])
def test_b2_throttle_a_bad_monotonic_clock_refuses_and_latches_never_hangs(tmp_path, how):
    async def go():
        ib, c = await _client_only(tmp_path)
        try:
            s = c.session
            s._tokens, base = 0.0, s._token_t
            s._mono = {"stuck": lambda: base, "backwards": lambda: base - 1.0,
                       "nan": lambda: float("nan")}[how]

            async def nosleep(_dt):
                await asyncio.sleep(0)                     # yields: a hang is a timeout, not a spin
            s._sleep = nosleep
            with pytest.raises(BrokerError, match="pacing"):
                await asyncio.wait_for(s.throttle(), 2.0)
            assert c._all_writes_latch is not None
        finally:
            await c.aclose()
    run(go())


def test_b2_throttle_is_bounded_on_the_wall_clock(tmp_path, monkeypatch):
    from stock_agent.ibkr import session as session_mod

    class Clock:
        t = session_mod.datetime(2026, 11, 24, 15, 0, tzinfo=session_mod.timezone.utc)

        @classmethod
        def now(cls, tz=None):
            cls.t = cls.t + timedelta(seconds=3)
            return cls.t
    monkeypatch.setattr(session_mod, "datetime", Clock)

    async def go():
        ib, c = await _client_only(tmp_path)
        try:
            s = c.session
            s._tokens = 0.0
            tick = {"m": s._token_t}

            def mono():
                tick["m"] += 1e-6                           # advances, never enough for a token
                return tick["m"]
            s._mono = mono

            async def nosleep(_dt):
                await asyncio.sleep(0)                     # yields: a hang is a timeout, not a spin
            s._sleep = nosleep
            with pytest.raises(BrokerError, match="wall-clock bound"):
                await asyncio.wait_for(s.throttle(), 2.0)
            assert c._all_writes_latch is not None
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- a contended mutex on the probe

def _hold_mutex(path, ready, release):
    with wil.mutex(path, 1.0):
        ready.set()
        release.wait(20)


def test_b2_risk_a_contended_safety_mutex_on_the_probe_buy_latches_and_says_hold_unverified(tmp_path):
    """Risk ruling 4 Dec: provably unsent, sticky latch at once, the durable HELD attempted
    and verified (here the same contention blocks it: "durable HOLD unverified"), never
    retried, the ticket never restored."""
    async def go():
        ib, c = await _armed(tmp_path)
        path = wil.interlock_path(c.orders)
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        proc = None
        try:
            _witness(c, tmp_path)

            def act(lane):
                nonlocal proc
                proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
                proc.start()
                assert ready.wait(20)
            _in_window(c, act)
            with pytest.raises(BrokerError) as ei:
                await _send(c, _quote(ib))
            assert ib.placed == [] and c._all_writes_latch is not None
            assert "Bot writes latched in this process; durable HOLD UNVERIFIED. Do not log in or take over under this receipt. Staffed broker route now." in str(ei.value), str(ei.value)
            assert "treat the bot as stopped" not in str(ei.value)
            assert c.orders.fence_state()["ticket"] is None                    # spent, never restored
        finally:
            release.set()
            if proc is not None:
                proc.join(20)
            await c.aclose()
        assert _rec_state(path) != wil.CLEAN
    run(go())


def _rec_state(path):
    rec, _ = wil.read_record(path)
    return None if rec is None else rec["state"]


def test_b2_risk_an_ordinary_pre_probe_call_on_a_contended_mutex_is_not_sent_and_not_latched(tmp_path):
    """Control for the narrow ruling: not a blanket change for ordinary calls."""
    async def go():
        ib, c = await _armed(tmp_path)
        path = wil.interlock_path(c.orders)
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
        proc.start()
        try:
            assert ready.wait(20)
            with pytest.raises(BrokerError, match="not sent"):
                c._send_fenced("cancel", lambda *a: None, 0, token={"msg": None})
            assert c._all_writes_latch is None
        finally:
            release.set()
            proc.join(20)
            await c.aclose()
    run(go())


# ------------------------------------------------------- (1) the send inside the flock

_PROBE_CHILD = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("free")
except BlockingIOError:
    print("busy")
"""


def _probe_flock(path):
    out = subprocess.run([sys.executable, "-c", _PROBE_CHILD, str(wil.mutex_path(path))],
                         capture_output=True, text=True, timeout=30)
    return out.stdout.strip()


def test_b2_1_real_sdk_a_second_process_cannot_take_the_flock_during_the_transport_write(tmp_path):
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        path = wil.interlock_path(c.orders)
        seen = []
        real_write = t.write

        def write(b):
            seen.append(_probe_flock(path))
            return real_write(b)
        t.write = write
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert len(t.frames) == 1 and seen == ["busy"], seen
            assert _probe_flock(path) == "free"                             # released on exit
        finally:
            await _rs_close(c, rc)
    run(go())


def test_b2_1_real_sdk_a_subprocess_holding_the_flock_means_nothing_is_sent(tmp_path):
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        path = wil.interlock_path(c.orders)
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
        proc.start()
        try:
            assert ready.wait(20)
            k, o = _rs_k(lib), _rs_o(lib)
            with pytest.raises(BrokerError, match="not sent"):
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert t.frames == []
        finally:
            release.set()
            proc.join(20)
            await _rs_close(c, rc)
    run(go())


_HOLD_CHILD = """
import sys
from pathlib import Path
from stock_agent.ibkr import write_interlock as wil
rec = wil.hold_all_writes(Path(sys.argv[1]), by="operator", reason="pause")
print("ok" if rec.get("all_writes") else "no")
"""


def test_b2_1_real_sdk_an_operator_hold_subprocess_that_returned_success_means_no_later_frame(tmp_path):
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        path = wil.interlock_path(c.orders)
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert len(t.frames) == 1
            out = subprocess.run([sys.executable, "-c", _HOLD_CHILD, str(path)], capture_output=True, text=True,
                                 timeout=60, cwd=str(ROOT), env={**os.environ, "PYTHONPATH": os.pathsep.join(
                                     [str(ROOT)] + [x for x in os.environ.get("PYTHONPATH", "").split(os.pathsep) if x])})
            assert out.stdout.strip() == "ok", out.stderr[-500:]
            k2, o2 = _rs_k(lib), _rs_o(lib, orderRef="sa-z-ps")
            with pytest.raises(BrokerError):
                c._send_fenced("submit", c.ib.placeOrder, k2, o2, token=c._order_token(k2, o2))
            assert len(t.frames) == 1, "a frame reached the transport after the operator hold returned"
            handed, why = wil.read_handed(path, (wil.read_record(path)[0] or {}).get("epoch_id"))
            assert why is None and [e["ref"] for e in handed if e.get("kind") == "order"] == ["sa-x-ps"]
        finally:
            await _rs_close(c, rc)
    run(go())


def test_b2_A_the_operator_verb_reports_a_handed_frame_and_never_says_nothing_was_sent(tmp_path):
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
    import io

    out = io.StringIO()
    code = op._hold_all_writes(tmp_path, "operator", "pause", Cfg(), lambda c: Alerts(), out)
    got = json.loads(out.getvalue())
    assert code == 0 and got["ok"]
    assert got["handed"]["frames"] == 1 and got["handed"]["refs"] == ["sa-probe-000000000001"], got["handed"]
    body = alerts[0][2]
    # B3 MIGRATION (risk on df08ece (4)): the pre-transport line proves only a POSSIBLE handoff
    assert "1 order frame(s) were possibly handed" in body and "may be at IBKR" in body
    assert "not confirmed" in body and "were handed" not in body
    assert "nothing was sent" not in body.lower() and "nothing is at ibkr" not in body.lower()


def test_b2_A_measured_flock_hold_time_of_one_send(tmp_path):
    """Measured (not a bound): the flock hold around one real-SDK send on this host; the
    provable bound is only the bot's own timeouts (MUTEX_BOT_S for a waiter), never that a
    syscall cannot stall."""
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        spans = []
        real = wil.mutex

        from contextlib import contextmanager

        @contextmanager
        def timed(path, *a, **k):
            with real(path, *a, **k):
                t0 = time.perf_counter()
                try:
                    yield
                finally:
                    spans.append(time.perf_counter() - t0)
        wil.mutex = timed
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
        finally:
            wil.mutex = real
            await _rs_close(c, rc)
        assert spans and max(spans) < wil.MUTEX_BOT_S, spans
        print(f"flock hold spans (s): {[round(x, 6) for x in spans]}")
    run(go())
