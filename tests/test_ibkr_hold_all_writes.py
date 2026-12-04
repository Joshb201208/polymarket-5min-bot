"""Hold-all-writes (design 4 Dec + Addendum 1, risk pre-ruling and clarifications).

M: the write mutex. A: the operator verb. W: the wire fence (frame classifier + single-use
order-frame tokens at the SDK's byte sink, the throttled queue drain too). B: strict
self-escalation on the first failed probe-stop proof. P: Stage 1 monitor-only after the
probe -- one initial protective stop through the trusted lane, nothing else.

Synthetic data only: U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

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


def test_w_place_order_field_positions_are_the_real_sdks():
    """The token matcher's ib_async 2.1.0 placeOrder / cancelOrder positions, from real bytes."""
    ib_async = pytest.importorskip("ib_async")
    from ib_async.client import Client

    from stock_agent.ibkr.client import IbkrClient as C

    ib = ib_async.IB()
    sent: list[bytes] = []
    ib.client.conn = type("Conn", (), {"sendMsg": lambda self, m: sent.append(m), "isConnected": lambda self: True})()
    ib.client.connState, ib.client._serverVersion = Client.CONNECTED, 176
    o = ib_async.StopOrder("SELL", 1, 27.0, tif="GTC", account="U0000001", orderRef="sa-x", outsideRth=True)
    k = ib_async.Stock("SPYX", "SMART", "USD")
    k.conId = 756733
    ib.client.placeOrder(7, k, o)
    ib.client.cancelOrder(7, "")
    f = sent[0][4:].split(b"\0")
    assert (f[C._F_ID], f[C._F_CON], f[C._F_ACTION], f[C._F_QTY], f[C._F_TYPE], f[C._F_AUX], f[C._F_TIF],
            f[C._F_ACCT], f[C._F_REF], f[C._F_RTH]) == (b"7", b"756733", b"SELL", b"1", b"STP", b"27.0", b"GTC",
                                                         b"U0000001", b"sa-x", b"1")
    assert wire_fence.classify(sent[0]) == ("order", 3) and wire_fence.classify(sent[1]) == ("order", 4)
    assert sent[1][4:].split(b"\0")[:3] == [b"4", b"1", b"7"]
    ib.client.connState = Client.DISCONNECTED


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


def _lane(c, ref):
    """The trusted lane, or (on the pre-hold head, for fail-before) no lane at all."""
    lane = getattr(c, "probe_stop_lane", None)
    return lane(ref) if lane is not None else _nullctx()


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


# =============================================================== W: tokens at the sink

def _wire(c):
    sent: list[bytes] = []
    return sent, (lambda m: sent.append(m))


def _armed_token(c, **kw):
    tok = dict(kw, gen=c.session.connection_generation, probe=False, used=False, op="test")
    c._wire_tokens.append(tok)
    return tok


def test_w_an_order_frame_without_its_exact_token_is_dropped_and_latches(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            assert c._wire_fence(HANDSHAKE, send) is not None or sent == [HANDSHAKE]
            assert c._wire_fence(frame(6, 2, 1, ""), send) is None and len(sent) == 2   # a read passes
            base = dict(msg=3, ref="sa-x", con=756733, action="SELL", qty=__import__("decimal").Decimal(1),
                        type="STP", lmt=None, aux=__import__("decimal").Decimal("27.0"), tif="GTC",
                        acct="U0000001", rth=False, order_id=None)
            _armed_token(c, **base)
            for bad in (place_frame(ref="sa-y"), place_frame(qty="2"), place_frame(action="BUY"),
                        place_frame(tif="DAY"), place_frame(rth="1"), place_frame(aux="26.0"),
                        place_frame(con=1), place_frame(acct="U0000002")):
                c._all_writes_latch = None
                c._post_probe_hold = c._interlock_hold = None
                c._wire_fence(bad, send)
                assert len(sent) == 2 and _latch(c) is not None, bad
        finally:
            await c.aclose()
    run(go())


def test_w_a_token_is_single_use_and_a_hold_before_the_drain_wins(tmp_path):
    from decimal import Decimal

    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            base = dict(msg=3, ref="sa-x", con=756733, action="SELL", qty=Decimal(1), type="STP", lmt=None,
                        aux=Decimal("27.0"), tif="GTC", acct="U0000001", rth=False, order_id=None)
            _armed_token(c, **base)
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1 and _latch(c) is None
            c._wire_fence(place_frame(), send)                     # a replay: no token left
            assert len(sent) == 1 and _latch(c) is not None
            # a queued, reserved frame loses to an operator hold that lands before the drain
            c2 = c
            c2._all_writes_latch = c2._post_probe_hold = c2._interlock_hold = None
            _armed_token(c2, **base)
            wil.hold_all_writes(wil.interlock_path(c2.orders), by="operator", reason="pause")
            c2._wire_fence(place_frame(), send)
            assert len(sent) == 1 and _latch(c2) is not None
        finally:
            await c.aclose()
    run(go())


def test_w_a_generation_change_voids_every_reservation(tmp_path):
    from decimal import Decimal

    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            sent, send = _wire(c)
            _armed_token(c, msg=4, order_id=7)
            c._on_generation_bump()
            assert c._wire_tokens == []
            _armed_token(c, msg=4, order_id=7, qty=Decimal(1))
            c._wire_tokens[0]["gen"] -= 1                          # reserved on an older socket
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
    """P2: at most the probe BUY and its one stop; a third reserved frame is still dropped."""
    from decimal import Decimal

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            sent, send = _wire(c)
            c._probe_wire_left = 1                                 # the BUY's frame is already out
            base = dict(msg=3, ref="sa-x", con=756733, action="SELL", qty=Decimal(1), type="STP", lmt=None,
                        aux=Decimal("27.0"), tif="GTC", acct="U0000001", rth=False, order_id=None)
            t = _armed_token(c, **base)
            t["probe"] = True
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1
            t = _armed_token(c, **base)
            t["probe"] = True
            c._wire_fence(place_frame(), send)
            assert len(sent) == 1 and _latch(c) is not None
        finally:
            await c.aclose()
    run(go())


def test_w_a_non_probe_reservation_never_passes_after_the_probe(tmp_path):
    from decimal import Decimal

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            sent, send = _wire(c)
            _armed_token(c, msg=3, ref="sa-x", con=756733, action="SELL", qty=Decimal(1), type="STP", lmt=None,
                         aux=Decimal("27.0"), tif="GTC", acct="U0000001", rth=False, order_id=None)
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


def test_a_durable_operator_hold_refuses_a_running_bots_own_cancel(tmp_path):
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
    eng.broker.probe_handed = lambda: True
    in_lane = []

    @contextlib.contextmanager
    def probe_stop_lane(ref):
        calls["lanes"].append(ref)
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
    from tests.test_ibkr_probe_lifecycle import _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    run(eng.run_ibkr_probe(_book))
    for o in list(world.alpaca.open_orders("SPYX")):
        world.alpaca._cancel(o)                                   # the stop went terminal
    calls["stop_cids"].clear()
    run(eng.ensure_protection())
    assert calls["stop_cids"], "the generic path did not try to re-place (control)"
    assert all(not cid.endswith("-ps") and lane == [] for cid, lane in calls["stop_cids"])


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
    assert any("may still be working or may have filled" in b and "no authority to trade" in b for b in bodies)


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
    """A real ib_async 2.1.0 Client whose byte sink is the bot's wire fence, recording what
    reaches the transport; throttled to one request per 0.2 s so frames queue in _msgQ."""
    ib_async = pytest.importorskip("ib_async")

    class Transport:
        def __init__(self):
            self.frames: list[bytes] = []

        def write(self, b):
            self.frames.append(bytes(b))

        def write_eof(self):
            pass

        def close(self):
            pass
    ib = ib_async.IB()
    rc, conn, t = ib.client, ib.client.conn, Transport()
    conn.transport = t
    rc.connState, rc._serverVersion = rc.CONNECTED, 176
    raw = conn.sendMsg
    conn.sendMsg = lambda b: c._wire_fence(b, raw)
    rc.MaxRequests, rc.RequestsInterval = 1, 0.2
    return ib_async, rc, t


def _ids(frames):
    return [wire_fence.classify(f)[1] for f in frames]


def test_w_real_sdk_reserved_frames_drain_and_unreserved_ones_do_not(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        ib_async, rc, t = _real_sdk_client(c)
        try:
            k = ib_async.Stock("SPYX", "SMART", "USD")
            k.conId = 756733
            o = ib_async.LimitOrder("BUY", 1, 30.0, orderRef="sa-0001", tif="DAY")
            rc.reqCurrentTime()                                          # sent now
            c._send_fenced("submit", rc.placeOrder, 5, k, o, token=c._order_token(k, o, order_id=5))
            rc.reqPositions()                                            # queued read
            assert len(rc._msgQ) == 2 and _ids(t.frames) == [49]
            await asyncio_sleep(0.7)
            assert _ids(t.frames) == [49, 3, 61] and _latch(c) is None
            rc.cancelOrder(5, "")                                        # never reserved
            await asyncio_sleep(0.5)
            assert _ids(t.frames) == [49, 3, 61] and _latch(c) is not None
        finally:
            rc.connState = rc.DISCONNECTED
            await c.aclose()
    run(go())


def test_w_real_sdk_a_hold_landing_while_frames_queue_wins(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        ib_async, rc, t = _real_sdk_client(c)
        try:
            k = ib_async.Stock("SPYX", "SMART", "USD")
            k.conId = 756733
            rc.reqCurrentTime()
            for i, ref in ((5, "sa-0001"), (6, "sa-0002")):
                o = ib_async.LimitOrder("BUY", 1, 30.0, orderRef=ref, tif="DAY")
                c._send_fenced("submit", rc.placeOrder, i, k, o, token=c._order_token(k, o, order_id=i))
            c._send_fenced("cancel", rc.cancelOrder, 5, "", token={"msg": 4, "order_id": 5})
            rc.reqPositions()
            assert len(rc._msgQ) == 4
            wil.hold_all_writes(wil.interlock_path(c.orders), by="operator", reason="pause")   # durable only
            await asyncio_sleep(1.2)
            assert _ids(t.frames) == [49, 61], "an order frame reached the transport after the hold"
            assert _latch(c) is not None and len(rc._msgQ) == 0
        finally:
            rc.connState = rc.DISCONNECTED
            await c.aclose()
    run(go())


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
