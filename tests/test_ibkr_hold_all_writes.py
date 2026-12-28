"""Hold-all-writes (design 4 Dec + Addendum 1, risk pre-ruling and clarifications).

M: the write mutex. A: the operator verb. W: the wire fence (frame classifier + single-use
exact rendered order frame of the one call in flight at the SDK's byte sink; nothing queued). B: strict
self-escalation on the first failed probe-stop proof. P: Stage 1 monitor-only after the
probe -- one initial protective stop through the trusted lane, nothing else.

Synthetic data only: U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import inspect
import io
import json
import multiprocessing
import struct
import time
from contextlib import nullcontext as _nullctx

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil

try:            # imported softly so the fail-before run on 21bd211 fails per test, not per module
    from stock_agent.ibkr import wire_fence
    from stock_agent.probe_policy import probe_stop_cid
except ImportError:  # pragma: no cover - only on the pre-hold head
    wire_fence = None  # type: ignore[assignment]

    def probe_stop_cid(ref):  # type: ignore[misc]
        return f"{ref}-ps"
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, req, run, stock  # noqa: F401
from tests.ibkr_mini_fake import Position
from tests.test_ibkr_entry_fence import SPYX_CON
from tests.test_ibkr_entry_fence import admitted_test_entry  # noqa: F401 - item 6 admission for the setup BUY

HANDSHAKE = b"API\0" + struct.pack(">I", 9) + b"v100..176"


def frame(*fields: object) -> bytes:
    body = b"".join(str(f).encode() + b"\0" for f in fields)
    return struct.pack(">I", len(body)) + body


def place_frame(*, order_id=7, con=756733, action="SELL", qty="1", otype="STP", lmt="", aux="27.0",
                tif="GTC", acct="U0000001", ref="sa-x", rth="0") -> bytes:
    """An ib_async 2.1.0 placeOrder frame (field positions pinned by the real-SDK test below)."""
    f = [""] * 36
    f[0], f[1], f[2], f[3], f[4] = 3, order_id, con, "SPYX", "STK"
    f[16], f[17], f[18], f[19], f[20], f[21], f[23], f[26], f[33] = action, qty, otype, lmt, aux, tif, acct, ref, rth
    return frame(*f)


def _rec(path):
    return wil.read_record(path)[0]


def _seed(path, state=wil.RUNNING, **extra):
    wil.write_state(path, state, nonce="0000feed", pid=1, **extra)


# =============================================================== W: frame classifier

@pytest.mark.parametrize("msg,kind", [
    (HANDSHAKE, "handshake"),
    (b"API\0" + struct.pack(">I", 18) + b"v100..176 +PACEAPI", "handshake"),
    (b"API\0v100..176", "bad"),                                 # unframed: not the SDK's bytes
    (b"API\0" + struct.pack(">I", 8) + b"v100..176", "bad"),    # wrong length
    (b"API\0" + struct.pack(">I", 9) + b"x100..176", "bad"),
    (frame(71, 2, 1, ""), "read"),                              # startApi
    (frame(6, 2, 1, ""), "read"),
    (frame(3, 7, 1), "order"), (frame(4, 1, 7, ""), "order"), (frame(21, 2, 7), "order"),
    (frame(15, 1, 1), "forbidden"), (frame(58, 1), "forbidden"), (frame(19, 1), "forbidden"),
    (frame(999, 1), "bad"), (frame(26, 1), "bad"), (frame(60, 1), "bad"),
    (b"\0\0\0\x0271", "bad"),                                   # no field terminator
    (b"\0\0\0\x05ab\0c\0", "bad"),                              # non-numeric id
    (b"\0\0\0\x09" + b"3\0" + b"7\0", "bad"),                   # length mismatch
    ("3\x007\x00", "bad"), (None, "bad"), (b"", "bad"),
])
def test_w_classify_fails_closed(msg, kind):
    assert wire_fence.classify(msg)[0] == kind


def test_w_id_tables_match_the_pinned_sdk_source():
    """Every request id ib_async 2.1.0's Client sends is classified; nothing else passes."""
    ib_client = pytest.importorskip("ib_async.client")
    import inspect
    import re

    src = inspect.getsource(ib_client)
    ids = {int(x) for x in re.findall(r"self\.send\(\s*(\d+)", src)}
    ids |= {int(x) for x in re.findall(r"fields\s*=\s*\[\s*(\d+)", src)}
    ids |= {int(x) for x in re.findall(r"^\s*(\d+),\s*#\s*[A-Z_]+ message type", src, re.M)}
    ids.add(71)                                                   # startApi: msg = "71\0..."
    assert ids <= wire_fence.SDK_IDS, sorted(ids - wire_fence.SDK_IDS)
    assert wire_fence.ORDER_IDS <= ids and wire_fence.FORBIDDEN_IDS <= ids


# =============================================================== M: the write mutex

def test_m_mutex_is_reentrant_per_thread_and_bounded(tmp_path):
    p = tmp_path / "orders.sqlite3.write-interlock"
    with wil.mutex(p, 0.1):
        with wil.mutex(p, 0.1):
            pass
        with pytest.raises(Exception):
            with wil.mutex(tmp_path / "other", 0.1):     # a second, different mutex: refused
                pass


def _hold_mutex(path, ready, release):
    with wil.mutex(path, 1.0):
        ready.set()
        release.wait(10)


def test_m_a_second_process_waits_then_times_out(tmp_path):
    p = tmp_path / "orders.sqlite3.write-interlock"
    _seed(p)
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_mutex, args=(p, ready, release))
    proc.start()
    try:
        assert ready.wait(20)
        t0 = time.monotonic()
        with pytest.raises(wil.MutexTimeout):
            with wil.mutex(p, 0.2):
                pass
        assert time.monotonic() - t0 < 2.0
        with pytest.raises(wil.HoldUnsafe):              # the operator verb never reports success
            wil.hold_all_writes(p, by="operator", reason="test", timeout_s=0.2)
        assert not _rec(p).get("all_writes")
    finally:
        release.set()
        proc.join(20)
    assert wil.hold_all_writes(p, by="operator", reason="test", timeout_s=2.0)["all_writes"] is True


# =============================================================== A: the operator verb

@pytest.mark.parametrize("state", [wil.RUNNING, wil.CLEAN, wil.CLEARED, wil.HELD, wil.FAULT])
def test_a_hold_all_writes_is_durable_sticky_and_idempotent(tmp_path, state):
    p = tmp_path / "orders.sqlite3.write-interlock"
    _seed(p, state)
    rec = wil.hold_all_writes(p, by="operator", reason="pause")
    assert rec["all_writes"] is True and rec["state"] == (state if state in (wil.HELD, wil.FAULT) else wil.HELD)
    assert rec["operator_hold"]["by"] == "operator" and rec["held_from"]["state"] == state
    again = wil.hold_all_writes(p, by="operator", reason="pause again")
    assert again == _rec(p) and again["all_writes"]
    for to in (wil.RUNNING, wil.CLEAN, wil.CLEARED):              # no clean / rearm in this release
        with pytest.raises(Exception):
            wil.cas(p, again["nonce"], to, expect=again["state"])
    assert wil.all_writes_held(_rec(p)) and "every write is held" in wil.read_state(p)[1]


def test_a_post_probe_is_set_when_a_ticket_was_ever_bound(tmp_path):
    p = tmp_path / "orders.sqlite3.write-interlock"
    _seed(p, post_probe=True)
    assert wil.hold_all_writes(p, by="operator", reason="x")["post_probe"] is True


@pytest.mark.parametrize("bad", [b"", b"{not json", b'{"state": "nope"}'])
def test_a_an_unreadable_record_is_unsafe_and_never_rewritten(tmp_path, bad):
    p = tmp_path / "orders.sqlite3.write-interlock"
    p.write_bytes(bad)
    with pytest.raises(wil.HoldUnsafe):
        wil.hold_all_writes(p, by="operator", reason="x")
    assert p.read_bytes() == bad


def test_a_a_failed_fsync_is_unsafe(tmp_path, monkeypatch):
    p = tmp_path / "orders.sqlite3.write-interlock"
    _seed(p)
    import os

    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("synthetic")))
    with pytest.raises(wil.HoldUnsafe):
        wil.hold_all_writes(p, by="operator", reason="x")


def test_a_operator_cli_exit_codes_and_no_agent_lock(tmp_path):
    from stock_agent import ibkr_operator as op

    class Cfg:
        DATA_DIR = str(tmp_path)
        BROKER = "ibkr"

    p = tmp_path / "ibkr_orders.sqlite3.write-interlock"
    _seed(p)
    (tmp_path / "agent.lock").write_text("")
    import fcntl

    fh = open(tmp_path / "agent.lock")                 # a running bot holds agent.lock
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    alerts = []

    class Alerts:
        def alert(self, *a, **k):
            alerts.append(a)

        async def flush(self):
            pass
    try:
        out = io.StringIO()
        code = op.main(["--by", "operator", "hold-all-writes", "--reason", "pause"], config=Cfg(),
                       alert_factory=lambda c: Alerts(), out=out)
        assert code == 0, out.getvalue()
        got = json.loads(out.getvalue())
        assert got["ok"] and got["result"]["all_writes"] and got["result"]["verified"] and alerts
        p.write_bytes(b"{corrupt")
        out = io.StringIO()
        assert op.main(["--by", "operator", "hold-all-writes", "--reason", "pause"], config=Cfg(),
                       alert_factory=lambda c: Alerts(), out=out) == 4
        got = json.loads(out.getvalue())
        assert got["unsafe"] and got["do_not_log_in"] and not got["ok"]
    finally:
        fh.close()


# =============================================================== client fixtures

async def _probe(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe

    return await _filled_probe(tmp_path)


def _stop_req(cid, qty=1):
    return req(side="sell", qty=qty, type="stop", stop_price=27.0, time_in_force="gtc",
               position_intent="sell_to_close", client_order_id=cid)


def _lane(c, ref, stop_price=27.0):
    """The trusted lane with the engine's grant (risk on bca40e6 (6): the exact stop price),
    or (on the pre-hold head, for fail-before) no lane at all; on bca40e6 the lane had no
    grant parameter."""
    import inspect

    lane = getattr(c, "probe_stop_lane", None)
    if lane is None:
        return _nullctx()
    from tests._probe_grant import grant_lane

    return grant_lane(c, ref, stop_price)


def _ref(c):
    """The probe's ref (falls back to the BUY on the wire on the pre-hold head)."""
    ref = getattr(c, "_probe_ref", None)
    return ref or next(t.order.orderRef for t in c.ib.trades()
                       if t.order.action == "BUY" and str(t.order.orderRef).startswith("sa-probe-"))


def _latch(c):
    return getattr(c, "_all_writes_latch", None)


def _crit(c):
    seen = []
    c.session._say = lambda lvl, title, body, key: seen.append((lvl, title, body))
    return seen


# =============================================================== P: Stage 1 monitor-only

def test_p_the_one_initial_stop_through_the_trusted_lane_is_admitted_once(tmp_path):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            n = len(ib.placed)
            with _lane(c, _ref(c)):
                await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
                assert len(ib.placed) == n + 1 and _latch(c) is None
                with pytest.raises(BrokerError, match="monitor-only"):
                    await c.submit_order(_stop_req(probe_stop_cid(_ref(c)) + "x"))
            assert len(ib.placed) == n + 1 and _latch(c) is not None
            assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("how", ["legacy_cid", "guessed_ps_cid", "lane_twice", "lane_other_ref"])
def test_p_no_other_submitter_can_spend_the_stop_slot(tmp_path, how):
    async def go():
        ib, c = await _probe(tmp_path)
        seen = _crit(c)
        try:
            n = len(ib.placed)
            with pytest.raises(BrokerError):
                if how == "legacy_cid":
                    await c.submit_order(_stop_req("sa-stop-SPYX-20261123-000000000001"))
                elif how == "guessed_ps_cid":                    # the right cid, no lane secret
                    await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
                elif how == "lane_twice":
                    with _lane(c, _ref(c)):
                        pass
                    with _lane(c, _ref(c)):
                        pass
                else:
                    with _lane(c, "sa-probe-000000000001"):
                        pass
            assert len(ib.placed) == n and _latch(c) is not None
            assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))
            assert any(lvl == "critical" for lvl, *_ in seen)
            with pytest.raises(BrokerError):                     # the slot is gone for good
                with _lane(c, _ref(c)):
                    await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
            assert len(ib.placed) == n
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("op", ["cancel_own_stop", "replace", "second_stop", "exit_lmt"])
def test_p_after_the_proven_stop_every_other_write_is_refused_and_latches(tmp_path, op):
    """Risk's counterexample: the stop exists (or went terminal); no cancel / re-place /
    exit is sent; the attempt latches every write and pages."""
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            with _lane(c, _ref(c)):
                bo = await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
            n, k = len(ib.placed), len(ib.cancelled)
            seen = _crit(c)
            with pytest.raises(BrokerError):
                if op == "cancel_own_stop":
                    await c.cancel_order(bo.id)
                elif op == "replace":
                    await c.replace_order(bo.id, stop_price=26.0)
                elif op == "second_stop":
                    await c.submit_order(_stop_req("sa-stop-SPYX-20261123-000000000002"))
                else:
                    await c.submit_order(req(side="sell", qty=1, type="limit", limit_price=29.0,
                                             time_in_force="day", client_order_id="sa-exit-0001",
                                             position_intent="sell_to_close"))
            assert (len(ib.placed), len(ib.cancelled)) == (n, k)
            assert _latch(c) is not None and any(lvl == "critical" for lvl, *_ in seen)
        finally:
            await c.aclose()
    run(go())


def test_p_a_raising_first_stop_spends_the_slot_and_is_never_retried(tmp_path):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            real = ib.placeOrder

            def boom(*a, **k):
                raise TimeoutError("synthetic")
            ib.placeOrder = boom
            with _lane(c, _ref(c)):
                with pytest.raises(Exception):
                    await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
                ib.placeOrder = real
                n = len(ib.placed)
                with pytest.raises(BrokerError):
                    await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
            assert len(ib.placed) == n
        finally:
            await c.aclose()
    run(go())


def test_p_a_restarted_client_after_the_probe_sends_nothing(tmp_path):
    from tests.test_ibkr_r15_a_clear import _restarted

    async def go():
        ib, c = await _probe(tmp_path)
        with _lane(c, _ref(c)):
            await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
        n, k = len(ib.placed), len(ib.cancelled)
        c2 = await _restarted(ib, c)
        try:
            with pytest.raises(BrokerError):
                with _lane(c2, _ref(c)):
                    await c2.submit_order(_stop_req(probe_stop_cid(_ref(c))))
            assert (len(ib.placed), len(ib.cancelled)) == (n, k)
        finally:
            await c2.aclose()
            await c.aclose()
    run(go())


# =============================================================== W: the exact frame at the sink

def _wire(c):
    sent: list[bytes] = []
    return sent, (lambda m: sent.append(m))


def _inflight(c, frm, *, probe=False, op="submit", msg=3):
    """The record ``_send_fenced`` holds for the ONE call in flight (frame = exact bytes)."""
    tok = {"msg": msg, "frame": frm, "real": False, "op": op, "gen": c.session.connection_generation,
           "probe": probe, "used": False, "handed": False}
    c._wire_inflight = tok
    return tok


def test_w_an_order_frame_with_no_call_in_flight_or_one_changed_byte_is_dropped_and_latches(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            assert c._wire_fence(HANDSHAKE, send) is not None or sent == [HANDSHAKE]
            assert c._wire_fence(frame(6, 2, 1, ""), send) is None and len(sent) == 2   # a read passes
            for bad in (place_frame(ref="sa-y"), place_frame(qty="2"), place_frame(action="BUY"),
                        place_frame(tif="DAY"), place_frame(rth="1"), place_frame(aux="26.0"),
                        place_frame(con=1), place_frame(acct="U0000002"), place_frame(order_id=8)):
                c._all_writes_latch = None
                c._post_probe_hold = c._interlock_hold = None
                _inflight(c, place_frame())
                c._wire_fence(bad, send)
                assert len(sent) == 2 and _latch(c) is not None, bad
            c._all_writes_latch = c._post_probe_hold = c._interlock_hold = None
            c._wire_inflight = None
            c._wire_fence(place_frame(), send)                       # exact bytes, but no call in flight
            assert len(sent) == 2 and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


def test_w_the_in_flight_frame_passes_once_and_a_hold_before_it_wins(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            t = _inflight(c, place_frame())
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1 and _latch(c) is None and t["handed"]
            c._wire_fence(place_frame(), send)                     # a replay in the same call
            assert len(sent) == 1 and _latch(c) is not None
            c._all_writes_latch = c._post_probe_hold = c._interlock_hold = None
            _inflight(c, place_frame())
            wil.hold_all_writes(wil.interlock_path(c.orders), by="operator", reason="pause")
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1 and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


def test_w_a_generation_change_voids_the_call_in_flight(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            t = _inflight(c, frame(4, 1, 7, ""), op="cancel", msg=4)
            c._on_generation_bump()
            assert t["used"] and c._wire_inflight is None
            t = _inflight(c, frame(4, 1, 7, ""), op="cancel", msg=4)
            t["gen"] -= 1                                          # rendered on an older socket
            c._wire_fence(frame(4, 1, 7, ""), send)
            assert sent == [] and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("msg", [frame(15, 1, 1), frame(58, 1), frame(999, 1), b"\0\0\0\x0271", frame(4, 1, 7, "")])
def test_w_forbidden_unknown_malformed_or_unreserved_frames_latch(tmp_path, msg):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            seen = _crit(c)
            assert c._wire_fence(msg, send) is None and sent == []
            assert _latch(c) is not None and any(lvl == "critical" for lvl, *_ in seen)
            assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))
        finally:
            await c.aclose()
    run(go())


def test_w_after_the_probe_only_the_two_authorized_frames_pass(tmp_path):
    """P2: at most the probe BUY and its one stop; a third in-flight probe frame is dropped."""
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            sent, send = _wire(c)
            c._probe_wire_left = 1                                 # the BUY's frame is already out
            _inflight(c, place_frame(), probe=True)
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1
            _inflight(c, place_frame(), probe=True)
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1 and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


def test_w_a_non_probe_frame_never_passes_after_the_probe(tmp_path):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            sent, send = _wire(c)
            _inflight(c, place_frame())
            c._wire_fence(place_frame(), send)
            assert sent == [] and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


# =============================================================== the latch itself

def test_latch_holds_in_memory_when_the_durable_write_and_the_page_fail(tmp_path, monkeypatch):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            monkeypatch.setattr(wil, "cas", lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic")))

            def page(*a, **k):
                raise RuntimeError("synthetic notifier")
            say, c.session._say = c.session._say, page
            c.hold_all_writes("test")
            c.session._say = say
            assert _latch(c) is not None
            n = len(ib.placed)
            with pytest.raises(BrokerError):
                await c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-0001"))
            assert len(ib.placed) == n
            c._wire_fence(frame(4, 1, 7, ""), lambda m: pytest.fail("sent"))
        finally:
            await c.aclose()
    run(go())


def test_latch_is_sticky_no_follow_up_clears_it(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            c.hold_all_writes("first")
            first = _latch(c)
            c.hold_all_writes("second")
            c._on_generation_bump()
            assert _latch(c) == first
            rec = _rec(wil.interlock_path(c.orders))
            assert rec["all_writes"] and rec["operator_hold"]["writer"] == "bot"
            with pytest.raises(BrokerError):
                await c.cancel_order("1")
        finally:
            await c.aclose()
    run(go())


def test_a_durable_operator_hold_refuses_a_running_bots_own_cancel(tmp_path, admitted_test_entry):
    """Risk clarification (1): no own-cancel exemption; the bot latches from the record."""
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        try:
            bo = await c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-0001"))
            wil.hold_all_writes(wil.interlock_path(c.orders), by="operator", reason="pause")
            k = len(ib.cancelled)
            with pytest.raises(BrokerError):
                await c.cancel_order(bo.id)
            assert len(ib.cancelled) == k and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


# =============================================================== engine: B, the lane, the BUY

def _engine(world, tmp_path, monkeypatch, **kw):
    """The lifecycle stub (tests/test_ibkr_probe_lifecycle.py) plus the adapter's unit-P /
    B surface as recorders: hold_all_writes, probe_handed, probe_stop_lane."""
    import contextlib

    from tests.test_ibkr_probe_lifecycle import _setup

    eng, calls = _setup(world, tmp_path, monkeypatch, **kw)
    calls["held"], calls["lanes"], calls["stop_cids"] = [], [], []
    eng.broker.hold_all_writes = calls["held"].append
    # B3 MIGRATION (risk on df08ece (6)): q7b pages consult the adapter's durable status;
    # this recorder models the adapter's read-back-verified durable HOLD once it was called
    eng.broker.durable_hold_verified = lambda: bool(calls["held"])
    eng.broker.probe_handed = lambda: True
    in_lane = []

    @contextlib.contextmanager
    def probe_stop_lane(ref, **kw):
        calls["lanes"].append(ref)
        calls.setdefault("grants", []).append(kw.get("stop_price"))
        in_lane.append(ref)
        try:
            yield
        finally:
            in_lane.pop()
    eng.broker.probe_stop_lane = probe_stop_lane
    real = eng.broker.submit_order

    async def submit(r):
        if r.type == "stop":
            calls["stop_cids"].append((r.client_order_id, list(in_lane)))
        return await real(r)
    eng.broker.submit_order = submit
    return eng, calls


def test_engine_the_probe_fill_protection_uses_the_trusted_lane_and_bound_cid(world, tmp_path, monkeypatch):
    from stock_agent.ledger import IntentStatus
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.FILLED
    assert calls["lanes"] == [REF] and calls["stop_cids"] == [(probe_stop_cid(REF), [REF])]
    assert calls["held"] == []


def test_engine_generic_protection_never_uses_the_lane(world, tmp_path, monkeypatch):
    """scheduler:2431's generic verify / ensure path builds the ordinary cid, outside the
    lane: at the adapter that is refused and latched (test_p_no_other_submitter_...)."""
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    run(eng.run_ibkr_probe(_book))
    for o in list(world.alpaca.open_orders("SPYX")):
        world.alpaca._cancel(o)                                   # the stop went terminal
    calls["stop_cids"].clear()
    run(eng.ensure_protection())
    # B2 (risk q7b oracle, stricter than 39a8d78): after the probe the engine never even
    # tries the generic re-place; it holds every write (sticky) and pages the staffed route
    assert calls["stop_cids"] == [], "the generic path tried to re-place after the probe"
    assert calls["held"], "no all-writes hold when the probe's stop went away"
    assert any("All bot writes held" in b for s, _t, b in eng.alerts if s == "critical")


def test_engine_b_the_first_failed_proof_latches_every_write(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    calls["proof"] = "no stop yet"
    run(eng.run_ibkr_probe(_book))
    assert len(calls["held"]) == 1 and REF in calls["held"][0] and "no stop yet" in calls["held"][0]


def test_engine_b_an_incoherent_mark_is_a_failed_proof_without_retry(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    marks = iter(range(100))
    eng.broker.probe_event_mark = lambda: next(marks)          # moves during every attempt
    run(eng.run_ibkr_probe(_book))
    assert calls["verify"] == ["SPYX"], "re-proved after an incoherent attempt"
    assert len(calls["held"]) == 1 and "event arrived during the stop proof" in calls["held"][0]


def test_engine_b_a_failing_hold_call_never_blocks_the_freeze_or_page(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import _book, _crit

    eng, calls = _engine(world, tmp_path, monkeypatch)
    calls["proof"] = "no stop yet"

    def boom(why):
        raise RuntimeError("synthetic")
    eng.broker.hold_all_writes = boom
    run(eng.run_ibkr_probe(_book))
    assert [k for k, _ in calls["freeze"]] == ["probe_stop"] and _crit(eng)


def test_engine_a_non_terminal_probe_buy_is_never_cancelled(world, tmp_path, monkeypatch):
    """Risk on Addendum 1 (a): no automatic cancel of the probe BUY; latch, outcome unknown,
    never 'nothing is at IBKR'."""
    from stock_agent.ledger import IntentStatus
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    cancels = []

    async def cancel(oid):
        cancels.append(oid)
    eng.broker.cancel_order = cancel

    async def never_terminal(oid, **kw):
        return await eng.broker.get_order(oid)
    world.price("SPYX", 40, spread=0.02)                          # the DAY limit rests unfilled
    eng.broker.wait_terminal = never_terminal
    res = run(eng.run_ibkr_probe(_book))
    assert cancels == [] and res.status == IntentStatus.AMBIGUOUS
    assert calls["held"] and REF in calls["held"][0]
    bodies = [b for _, _, b in eng.alerts]
    assert not any("Nothing is at IBKR" in b for b in bodies)
    # B3 MIGRATION (risk on df08ece (6)): the one exact q7b body (verified durable HOLD),
    # never a free-text variant; stricter than the earlier phrase match
    from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED, probe_q7b_page
    want = probe_q7b_page(durable_verified=True, buy_verified=False, stop=PROBE_STOP_UNVERIFIED)
    assert any(b.split("\nObserved: ")[0] == want for b in bodies), bodies


def test_engine_a_refused_send_before_handoff_is_still_a_plain_refusal(world, tmp_path, monkeypatch):
    from stock_agent.ledger import IntentStatus
    from tests.test_ibkr_probe_lifecycle import _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    eng.broker.probe_handed = lambda: False

    async def submit(r):
        raise BrokerError("guard", "IBKR stage 1 probe: ticket changed; not sent")
    eng.broker.submit_order = submit
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.REJECTED and calls["held"] == []


@pytest.mark.parametrize("late_fill", [False, True])
def test_a_pending_probe_buy_cancel_is_denied_and_a_late_fill_sends_nothing(tmp_path, late_fill):
    """Risk on Addendum 1 (a), adapter level: with the probe BUY still working, the bot's own
    cancel of it is refused and latches; a fill that lands after the latch gets no stop (the
    lane and the submit are refused); zero CANCEL and zero SELL reach the wire."""
    from tests.test_ibkr_entry_fence import _send
    from tests.test_ibkr_probe_send import _armed, _quote

    async def go():
        ib, c = await _armed(tmp_path)
        seen = _crit(c)
        try:
            got = await _send(c, _quote(ib))
            t = next(t for t in ib.trades() if t.order.orderRef == got["ref"])
            n = len(ib.placed)
            try:
                await c.cancel_order(str(t.order.orderId))
                refused = False
            except BrokerError:
                refused = True
            assert ib.cancelled == [] and refused                  # behaviour first (fail-before)
            assert getattr(c, "_all_writes_latch", None) is not None
            assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))
            assert any(lvl == "critical" for lvl, *_ in seen)
            if late_fill:
                ib.fill(t, 1, 30.0, "0000e1").execution.time = ib.now
                ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 1.0, 30.0)]
            with pytest.raises(BrokerError):
                with _lane(c, _ref(c)):
                    await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
            assert len(ib.placed) == n and ib.cancelled == []
            assert not any(o.action == "SELL" for _, o in ib.placed)
        finally:
            await c.aclose()
        assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))   # close never undoes it
    run(go())


# =============================================================== W on the real SDK's queue

def _real_sdk_client(c):
    """A real ib_async 2.1.0 IB wired into the bot client ``c`` (``c.ib``: the exact-frame
    renderer and ``_wire_required`` see the real SDK), its byte sink the bot's wire fence,
    recording what reaches the transport. API ready, next order id 5; throttled to one
    request per 0.2 s so a frame can be forced into ``_msgQ``."""
    ib_async = pytest.importorskip("ib_async")

    class Transport:
        def __init__(self):
            self.frames: list[bytes] = []
            self.boom: BaseException | None = None

        def write(self, b):
            self.frames.append(bytes(b))
            if self.boom is not None:
                raise self.boom

        def write_eof(self):
            pass

        def close(self):
            pass
    ib = ib_async.IB()
    rc, conn, t = ib.client, ib.client.conn, Transport()
    conn.transport = t
    rc.connState, rc._serverVersion = rc.CONNECTED, 176
    rc._apiReady, rc._reqIdSeq = True, 5
    raw = conn.sendMsg
    conn.sendMsg = lambda b: c._wire_fence(b, raw)
    rc.MaxRequests, rc.RequestsInterval = 1, 0.2
    c.ib = ib
    return ib_async, rc, t


def _ids(frames):
    return [wire_fence.classify(f)[1] for f in frames]


def _rs_k(ib_async, **kw):
    k = ib_async.Stock("SPYX", "SMART", "USD")
    k.conId = 756733
    for a, v in kw.items():
        setattr(k, a, v)
    return k


def _rs_o(ib_async, **kw):
    o = ib_async.StopOrder("SELL", 1, 27.0, orderRef="sa-x-ps", tif="GTC", account="U0000001")
    for a, v in kw.items():
        setattr(o, a, v)
    return o


async def _rs(tmp_path, *, stage=2):
    from tests.test_ibkr_probe_send import _client

    ib, c = await _client(tmp_path, stage=stage, lot=0)
    lib, rc, t = _real_sdk_client(c)
    rc.MaxRequests = 0                      # unthrottled unless a test says otherwise
    return lib, c, rc, t


async def _rs_close(c, rc):
    rc.connState = rc.DISCONNECTED
    await c.aclose()


def test_w_real_sdk_the_rendered_frame_is_the_sdks_own_bytes_and_passes_once(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            seen = []
            real_render = c._render_frame

            def spy(tok):
                out = real_render(tok)
                seen.append(out)
                return out
            c._render_frame = spy
            c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert o.orderId == 5 and _ids(t.frames) == [3] and _latch(c) is None
            assert seen[0] == (t.frames[0], None), "the rendered frame is not the SDK's own bytes"
            assert t.frames[0][4:].split(b"\0")[:3] == [b"3", b"5", b"756733"]
            c._wire_fence(t.frames[0], t.write)                    # replayed bytes: nothing in flight
            assert len(t.frames) == 1 and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())


RS_ORDER_MUT = [("transmit", False), ("parentId", 9), ("ocaGroup", "g1"), ("ocaType", 1), ("outsideRth", True),
                ("hidden", True), ("displaySize", 1), ("goodTillDate", "20261209 20:00:00"),
                ("goodAfterTime", "20261209 15:00:00"), ("orderRef", "sa-y-ps"), ("account", "U0000002"),
                ("tif", "DAY"), ("whatIf", True), ("lmtPrice", 26.5), ("auxPrice", 26.0), ("totalQuantity", 2),
                ("action", "BUY"), ("orderType", "STP LMT"), ("faGroup", "g"), ("orderId", 6)]
RS_CONTRACT_MUT = [("symbol", "SPYY"), ("exchange", "ARCA"), ("primaryExchange", "ARCA"), ("currency", "EUR"),
                   ("secType", "OPT"), ("conId", 1)]


@pytest.mark.parametrize("where,attr,val", [("order", a, v) for a, v in RS_ORDER_MUT]
                         + [("contract", a, v) for a, v in RS_CONTRACT_MUT],
                         ids=[f"order-{a}" for a, _ in RS_ORDER_MUT] + [f"contract-{a}" for a, _ in RS_CONTRACT_MUT])
def test_w_real_sdk_one_field_changed_after_rendering_never_reaches_the_wire(tmp_path, where, attr, val):
    """Risk on bca40e6 (1): the token is the whole immutable frame, the allocated order id
    and every contract field included; a mutation between render and serialize is dropped,
    latches every write, and the caller learns "delivery not provable"."""
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)

            def mutate_then_place(k, o):
                setattr(o if where == "order" else k, attr, val)
                return rc.placeOrder(o.orderId, k, o)
            with pytest.raises(BrokerError) as ei:
                c._send_fenced("submit", mutate_then_place, k, o, token=c._order_token(k, o))
            assert ei.value.kind == "unknown" and ei.value.uncertain
            assert _ids(t.frames) == [] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_a_new_order_token_never_admits_a_modify_of_a_live_order_id(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert o.orderId == 5 and _ids(t.frames) == [3]
            o2 = _rs_o(lib)                                          # a new order: id allocated = 6
            with pytest.raises(BrokerError):
                c._send_fenced("submit", lambda k, o: rc.placeOrder(5, k, o), k, o2, token=c._order_token(k, o2))
            assert o2.orderId == 6 and _ids(t.frames) == [3] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_a_busy_sdk_queue_refuses_before_the_call_nothing_queued(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            rc.MaxRequests = 1
            rc.reqCurrentTime()                                      # the throttle window is full
            k, o = _rs_k(lib), _rs_o(lib)
            called = []
            with pytest.raises(BrokerError) as ei:
                c._send_fenced("submit", lambda *a: called.append(a), k, o, token=c._order_token(k, o))
            assert ei.value.kind == "guard" and not getattr(ei.value, "uncertain", False)
            assert called == [] and _ids(t.frames) == [49] and len(rc._msgQ) == 0 and _latch(c) is None
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_a_frame_forced_into_the_queue_is_unknown_and_its_later_drain_is_dropped(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            rc.MaxRequests, rc.RequestsInterval = 1, 0.2

            def queue_then_place(k, o):
                rc.reqCurrentTime()                                  # fills the window inside the call
                return c.ib.placeOrder(k, o)
            with pytest.raises(BrokerError) as ei:
                c._send_fenced("submit", queue_then_place, k, o, token=c._order_token(k, o))
            assert ei.value.uncertain and _latch(c) is not None and len(rc._msgQ) == 1
            await asyncio_sleep(0.6)                                 # the SDK drains it: the sink drops it
            assert _ids(t.frames) == [49] and len(rc._msgQ) == 0
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_a_transport_raise_after_handoff_is_possibly_sent_never_replayed(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            t.boom = OSError("synthetic transport")
            with pytest.raises(BrokerError) as ei:
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert ei.value.kind == "unknown" and ei.value.uncertain and "possibly sent" in str(ei.value)
            assert _ids(t.frames) == [3] and _latch(c) is not None
            t.boom = None
            with pytest.raises(BrokerError):
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert _ids(t.frames) == [3]
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_a_call_that_returns_without_emitting_is_unknown_and_latches(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)
            with pytest.raises(BrokerError) as ei:
                c._send_fenced("submit", lambda *a: None, k, o, token=c._order_token(k, o))
            assert ei.value.uncertain and t.frames == [] and _latch(c) is not None
            assert c._wire_inflight is None
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_a_generation_bump_inside_the_call_drops_the_frame(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k, o = _rs_k(lib), _rs_o(lib)

            def bump_then_place(k, o):
                c.session.connection_generation += 1
                return c.ib.placeOrder(k, o)
            with pytest.raises(BrokerError):
                c._send_fenced("submit", bump_then_place, k, o, token=c._order_token(k, o))
            assert t.frames == [] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_exact_cancel_and_exercise_frames(tmp_path):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            o = _rs_o(lib, orderId=7)
            c._send_fenced("cancel", c.ib.cancelOrder, o, token=c._cancel_token(o))
            assert _ids(t.frames) == [4] and t.frames[0][4:].split(b"\0")[:3] == [b"4", b"1", b"7"]
            with pytest.raises(BrokerError):                          # a cancel of a different id
                c._send_fenced("cancel", lambda o: rc.cancelOrder(8, ""), o, token=c._cancel_token(o))
            assert _ids(t.frames) == [4] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
        lib, c, rc, t = await _rs(tmp_path / "x")
        try:
            opt = lib.Option("SPYX", "20261218", 30.0, "C", "SMART", currency="USD")
            opt.conId = 1000001
            args = (opt, 1, 1, "U0000001", 0)
            c._send_fenced("exercise", c.ib.exerciseOptions, *args, token=c._exercise_token(*args))
            assert _ids(t.frames) == [21] and _latch(c) is None
            with pytest.raises(BrokerError):                          # quantity changed after rendering
                c._send_fenced("exercise", lambda *a: c.ib.exerciseOptions(opt, 1, 2, "U0000001", 0), *args,
                               token=c._exercise_token(*args))
            assert _ids(t.frames) == [21] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_real_sdk_an_unpinned_sdk_version_is_a_hook_gap_and_sends_nothing(tmp_path, monkeypatch):
    import importlib.metadata as md

    from stock_agent.ibkr import client as cmod

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            real = md.version
            monkeypatch.setattr(md, "version", lambda n: "2.1.1" if n == "ib_async" else real(n))
            assert "2.1.1 is not the pinned 2.1.0" in (cmod.sdk_pin_why() or "")
            assert "not the pinned 2.1.0" in (c._hook_gaps() or "")
            k, o = _rs_k(lib), _rs_o(lib)
            with pytest.raises(BrokerError) as ei:
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o))
            assert ei.value.kind == "guard" and t.frames == []
        finally:
            await _rs_close(c, rc)
    run(go())


def test_w_the_production_ib_and_any_subclass_or_wrapper_is_real(tmp_path):
    """Lead (d): the fake-only path (no exact frame) is unreachable for a real SDK object."""
    ib_async = pytest.importorskip("ib_async")
    from types import SimpleNamespace

    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.ib_api import make_ib

    class Sub(ib_async.IB):
        pass
    for ib in (make_ib(), Sub(), SimpleNamespace(client=ib_async.IB().client)):
        c = IbkrClient.__new__(IbkrClient)
        c.ib = ib
        assert c._wire_required(), type(ib)


def test_w_option_previews_are_off_in_this_release_at_every_stage(monkeypatch):
    from stock_agent.ibkr import entry_fence
    from stock_agent.ibkr import options_exec_ibkr as ox

    for cap in (1, 2, 3):
        monkeypatch.setattr(entry_fence, "STAGE_CAP", cap)
        assert ox.option_preview_off(), cap


async def asyncio_sleep(s):
    import asyncio

    await asyncio.sleep(s)


# ============================================ graceful stop under HELD (SendSIGKILL budget 105 s)

@pytest.mark.parametrize("how", ["bot_latch", "operator_hold", "mutex_wedged"])
def test_graceful_close_under_held_is_far_inside_the_systemd_stop_budget(tmp_path, how):
    async def go():
        ib, c = await _probe(tmp_path)
        path = wil.interlock_path(c.orders)
        proc = None
        if how == "bot_latch":
            c.hold_all_writes("test: graceful close under the bot latch")
        else:
            assert wil.hold_all_writes(path, by="ops", reason="test hold", writer="operator",
                                       timeout_s=wil.MUTEX_OPERATOR_S)
        if how == "mutex_wedged":                       # another process sits on the mutex
            ctx = multiprocessing.get_context("spawn")
            ready, release = ctx.Event(), ctx.Event()
            proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
            proc.start()
            assert ready.wait(30)
        t0 = time.monotonic()
        try:
            await c.aclose()
        finally:
            took = time.monotonic() - t0
            if proc is not None:
                release.set()
                proc.join(30)
        assert wil.all_writes_held(_rec(path))           # close never undoes a hold
        assert took < 10.0, took
        print(f"graceful-close[{how}]={took:.3f}s")
    run(go())


# ============================== security on bca40e6 (S-a): handed only at actual admission

@pytest.mark.parametrize("how", ["operator_hold_before_the_fence", "sdk_raises_after_admission"])
def test_s_a_the_probe_counts_as_handed_only_once_the_fence_admitted_it(tmp_path, how):
    from tests.test_ibkr_entry_fence import _send
    from tests.test_ibkr_probe_send import _armed, _quote

    async def go():
        ib, c = await _armed(tmp_path)
        try:
            n = len(ib.placed)
            if how == "operator_hold_before_the_fence":
                gate = c._socket_gate

                def gate_then_hold(*a, **k):
                    out = gate(*a, **k)
                    wil.hold_all_writes(wil.interlock_path(c.orders), by="operator", reason="pause")
                    return out
                c._socket_gate = gate_then_hold
            else:
                def boom(*a, **k):
                    raise OSError("synthetic SDK failure")
                ib.placeOrder = boom
            with pytest.raises(BrokerError if how == "operator_hold_before_the_fence" else OSError) as ei:
                await _send(c, _quote(ib))
            assert len(ib.placed) == n
            if how == "operator_hold_before_the_fence":
                assert ei.value.kind == "guard" and not ei.value.uncertain
                assert c.probe_handed() is False, "a provably unsent probe was reported as handed"
                assert getattr(c, "_post_probe_hold", None) is None or "probe send raised" not in c._post_probe_hold
            else:
                assert c.probe_handed() is True, "an admitted probe whose SDK call raised is not handed"
                assert c._post_probe_hold is not None
        finally:
            await c.aclose()
    run(go())


# ============================== risk on bca40e6 (6): the engine's grant binds the one stop

@pytest.mark.parametrize("bad", ["qty2", "buy", "price_1", "price_29_99", "price_45", "ext_hours", "no_grant"])
def test_6_a_request_in_the_lane_that_is_not_the_grant_latches_spends_the_slot_and_sends_nothing(tmp_path, bad):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ref = _ref(c)
            cid = probe_stop_cid(ref)
            r = {"qty2": _stop_req(cid, qty=2), "buy": req(side="buy", qty=1, type="stop", stop_price=27.0,
                                                            time_in_force="gtc", position_intent="buy_to_open",
                                                            client_order_id=cid),
                 "price_1": req(side="sell", qty=1, type="stop", stop_price=1.0, time_in_force="gtc",
                                position_intent="sell_to_close", client_order_id=cid),
                 "price_29_99": req(side="sell", qty=1, type="stop", stop_price=29.99, time_in_force="gtc",
                                    position_intent="sell_to_close", client_order_id=cid),
                 "price_45": req(side="sell", qty=1, type="stop", stop_price=45.0, time_in_force="gtc",
                                 position_intent="sell_to_close", client_order_id=cid),
                 "ext_hours": req(side="sell", qty=1, type="stop", stop_price=27.0, time_in_force="gtc",
                                  position_intent="sell_to_close", client_order_id=cid, extended_hours=True),
                 "no_grant": _stop_req(cid)}[bad]
            n, rec0 = len(ib.placed), c.orders.get(cid) if hasattr(c.orders, "get") else None
            if bad == "no_grant" and "binding" in inspect.signature(c.probe_stop_lane).parameters:
                # B2 (risk on 39a8d78 (ii), stricter): no grant = the lane itself refuses at
                # entry and latches; nothing in or after it can spend the slot
                with pytest.raises(BrokerError):
                    with _lane(c, ref, stop_price=None):
                        pass
                assert len(ib.placed) == n and _latch(c) is not None
                with pytest.raises(BrokerError):
                    await c.submit_order(_stop_req(cid))
                with pytest.raises(BrokerError):                     # never a second opening
                    with _lane(c, ref, stop_price=27.0):
                        pass
                assert len(ib.placed) == n
                assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))
                if rec0 is None and hasattr(c.orders, "get"):
                    assert c.orders.get(cid) is None, "a durable id-map row / release was written"
                return
            with _lane(c, ref, stop_price=None if bad == "no_grant" else 27.0):
                with pytest.raises(BrokerError):
                    await c.submit_order(r)
                assert len(ib.placed) == n and _latch(c) is not None
                with pytest.raises(BrokerError):                     # the exact stop: no retry
                    await c.submit_order(_stop_req(cid))
            assert len(ib.placed) == n
            assert wil.all_writes_held(_rec(wil.interlock_path(c.orders)))
            if rec0 is None and hasattr(c.orders, "get"):
                assert c.orders.get(cid) is None, "a durable id-map row / release was written"
        finally:
            await c.aclose()
    run(go())


def test_6_the_exact_granted_stop_passes_once(tmp_path):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            n = len(ib.placed)
            with _lane(c, _ref(c), stop_price=27.0):
                await c.submit_order(_stop_req(probe_stop_cid(_ref(c))))
            assert len(ib.placed) == n + 1 and _latch(c) is None
            cid = probe_stop_cid(_ref(c))
            assert next(t for t in ib.trades() if t.order.orderRef == cid).order.auxPrice == 27.0
        finally:
            await c.aclose()
    run(go())


def test_6_the_engine_grants_the_policy_price_from_the_broker_fill_before_the_lane(world, tmp_path, monkeypatch):
    from stock_agent.broker import round_price
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    run(eng.run_ibkr_probe(_book))
    assert calls["lanes"] == [REF] and len(calls["grants"]) == 1
    g = calls["grants"][0]
    rec = eng._kv_get(eng.PROBE_GRANT_KEY + REF)
    assert rec is not None and float(rec["stop"]) == g == round_price(g) and g > 0
    assert run(eng._stop_price_for("SPYX", float(rec["fill"]))) == pytest.approx(g, abs=0.005)


# ============================== lead scope ruling: own cancel under an ordinary HELD

@pytest.mark.parametrize("state", ["ordinary_held", "all_writes", "post_probe"])
def test_own_cancel_goes_under_an_ordinary_held_but_not_under_all_writes_or_post_probe(tmp_path, state, admitted_test_entry):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        try:
            bo = await c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-0001"))
            path = wil.interlock_path(c.orders)
            with wil.mutex(path):
                rec, _ = wil.read_record(path)
                extra = {} if state == "ordinary_held" else {"all_writes": True}
                if state == "post_probe":
                    extra["post_probe"] = True
                wil.cas(path, rec["nonce"], wil.HELD, expect=rec["state"], prior=rec["state"], **extra)
            k = len(ib.cancelled)
            if state == "ordinary_held":
                await c.cancel_order(bo.id)
                assert len(ib.cancelled) == k + 1 and _latch(c) is None
                with pytest.raises(BrokerError):                     # a new order is still held
                    await c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-0002"))
            else:
                with pytest.raises(BrokerError):
                    await c.cancel_order(bo.id)
                assert len(ib.cancelled) == k and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


# ============================== security on bca40e6 (S-c): unset fields and exercise fields

@pytest.mark.parametrize("attr,val", [("auxPrice", 1.0), ("lmtPrice", 1.0)])
def test_s_c_an_unset_price_field_becoming_set_never_reaches_the_wire(tmp_path, attr, val):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            k = _rs_k(lib)
            o = lib.LimitOrder("BUY", 1, 30.0, orderRef="sa-0001", tif="DAY", account="U0000001")
            if attr == "lmtPrice":
                o = _rs_o(lib)                                       # STP: lmtPrice unset

            def set_then_place(k, o):
                setattr(o, attr, val)
                return rc.placeOrder(o.orderId, k, o)
            with pytest.raises(BrokerError):
                c._send_fenced("submit", set_then_place, k, o, token=c._order_token(k, o))
            assert t.frames == [] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())


@pytest.mark.parametrize("i,val", [(1, 2), (2, 2), (3, "U0000002"), (4, 1)], ids=["action", "qty", "account", "override"])
def test_s_c_one_changed_exercise_field_never_reaches_the_wire(tmp_path, i, val):
    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            opt = lib.Option("SPYX", "20261218", 30.0, "C", "SMART", currency="USD")
            opt.conId = 1000001
            args = (opt, 1, 1, "U0000001", 0)
            bad = list(args)
            bad[i] = val
            with pytest.raises(BrokerError):
                c._send_fenced("exercise", lambda *a: c.ib.exerciseOptions(*bad), *args,
                               token=c._exercise_token(*args))
            assert t.frames == [] and _latch(c) is not None
        finally:
            await _rs_close(c, rc)
    run(go())
