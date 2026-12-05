"""Risk BLOCK on C e5c749a, items K1-K4. Synthetic fixtures only; real files, real write-
interlock CAS / fsync / flock, real fence, real scheduler run and the real entrypoint.

K1  a spent (burned) bootstrap clear is never an ordinary hold: own cancels refused at
    both fence callers (``_send_fenced`` and the wire sink); its boot page says so.
K2  once close has decided (any outcome, the outer timeout included) no owner-thread
    path writes the interlock record (Risk's reproduction; teardown generation change;
    late clock fault; late fill evidence kept).
K3  ``_post_probe_lost``'s HELD failing (exception or a read-back that is not exact)
    sets ``_hold_unsaved``: close writes nothing, 75.
K4  the typed exit survives ``StockAgentScheduler.run`` raising.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import threading
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import client as cl
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_bootstrap_interlock import DB, _epoch, _phase_marker, dress  # noqa: F401
from tests.test_ibkr_c_retire import (PAGE_KEY, _armed_client, _body, _eio_interlock_temp, _exit_code, _fresh,
                                      _path, _peer_rewrites_after_the_cas, _rec, _row_ordinary_hold, _row_sell_latch_failed, _says)
from tests.test_ibkr_equity import _MARKER, _gateway_marker, make, run  # noqa: F401
from tests.test_ibkr_hold_all_writes import _inflight, frame

INTERLOCK_TITLE = "IBKR order writes held: write interlock"
POST_PROBE_TITLE = "IBKR probe: connection changed, all writes held"


def _held_lock(c):
    """The close-request lock (``_retry_cv``) really held by another thread until released."""
    held, release = threading.Event(), threading.Event()

    def worker():
        with c._retry_cv:
            held.set()
            release.wait(20)
    th = threading.Thread(target=worker, daemon=True)
    th.start()
    assert held.wait(5)
    return th, release


# ================================================================== K1: a burned record

async def _burned(data):
    """The never-armed burn row: an exact CLEARED candidate, a transport-only connect
    failure, a graceful close: the record carries bootstrap_burned."""
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    ib, c = make()
    ib.now = datetime.now(timezone.utc)
    ib.positions = []
    ib.fail_connect = 99
    c.orders = SqliteOrderStore(data / DB)
    _says(c)
    assert not await c.connect()
    await c.aclose()
    c.orders.close()
    rec = wil.read_record(data / (DB + ".write-interlock"))[0]
    assert rec.get("bootstrap_burned") is True, rec
    return data


async def _ordinary_held(tmp_path, mp):
    """Control: a genuine ordinary HELD left by close (C9 (iii))."""
    _ib, c = await _armed_client(tmp_path)
    _says(c)
    _row_ordinary_hold(c, mp)
    await c.aclose()
    c.orders.close()
    rec = wil.read_record(_path(c))[0]
    assert rec["state"] == wil.HELD and not rec.get("bootstrap_burned")
    return tmp_path


def _own_cancel_at_both_callers(c):
    """(fence verdict, _send_fenced reached the SDK call, the wire sink handed the frame)."""
    why = c._fence_why(own_cancel=True)
    called: list = []
    try:
        c._send_fenced("cancel", lambda *a: called.append(a), token={"msg": 4})
    except BrokerError:
        pass
    c._all_writes_latch = c._post_probe_hold = None           # the sink is judged on its own
    sent: list = []
    _inflight(c, frame(4, 1, 7, ""), op="cancel", msg=4)
    c._wire_fence(frame(4, 1, 7, ""), sent.append)
    return why, bool(called), bool(sent)


@pytest.mark.parametrize("part", ["arm_and_page", "own_cancel_at_both_callers"])
def test_k1_a_fresh_client_on_a_burned_record_refuses_to_arm_and_refuses_own_cancel(tmp_path, dress, part):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def go():
        await _burned(data)
        from stock_agent.ibkr.orders_store import SqliteOrderStore
        ib, c2 = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        c2.orders = SqliteOrderStore(data / DB)
        said = _says(c2)
        try:
            if part == "arm_and_page":
                await c2.connect()
                assert c2._interlock_armed is False
                bodies = [b for _l, t, b, _k in said if t == INTERLOCK_TITLE]
                assert bodies and all("own cancels are held too" in b and "own cancels still go" not in b
                                      for b in bodies), said
                rec = wil.read_record(data / (DB + ".write-interlock"))[0]
                assert all(rec["why"] not in b and rec["epoch_id"] not in b for b in bodies), said   # G2
            else:
                (why, latch), called, sent = _own_cancel_at_both_callers(c2)
                assert why == "own cancel refused: a spent bootstrap clear is not an ordinary hold"
                assert latch is False and not called and not sent      # neither caller lets it out
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_k1_control_a_genuine_ordinary_hold_keeps_its_own_cancel_exemption(tmp_path, monkeypatch):
    async def go():
        await _ordinary_held(tmp_path, monkeypatch)
        monkeypatch.undo()
        _ib2, c2 = await _fresh(tmp_path)
        said = _says(c2)
        try:
            await c2.connect()
            assert c2._interlock_armed is False
            (why, latch), called, sent = _own_cancel_at_both_callers(c2)
            assert (why, latch) == (None, False) and called and sent
            c2._wire_inflight = None
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


# ================================================================== K2: nothing after the decision

def test_k2_risk_repro_a_live_suspended_proof_in_the_supervisors_admit_on_the_timeout_path(
        tmp_path, dress, monkeypatch):
    """Risk K2's reproduction: the start proof is live and suspended inside the SUPERVISOR's
    ``_admit`` (a reconnect after a transport-only failure), the close-request lock is held
    by another thread: close times out (75). ``session.aclose()`` then cancels the
    supervisor; its cancelled ``_admit`` must not CAS the record or page again."""
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        ib.fail_connect = 1                                   # the first attempt: transport-only
        c.orders = SqliteOrderStore(data / DB)
        said = _says(c)
        entered = asyncio.Event()
        real_sleep = asyncio.sleep
        c.session._sleep = lambda s: real_sleep(0.01)          # the supervisor's backoff, short
        _phase_marker(data)                                    # start A: the read_only Gateway

        async def suspended_inventory(self):
            entered.set()
            await asyncio.Event().wait()                      # the proof read never answers
        monkeypatch.setattr(cl.IbkrClient, "bootstrap_inventory", suspended_inventory)
        assert not await c.connect()
        await asyncio.wait_for(entered.wait(), 10)
        sup = c.session._supervisor
        assert sup is not None and not sup.done()
        assert c._proof_begun and c._bootstrap_pending is not None and _rec(c).get("proof_started")
        th, release = _held_lock(c)
        c.CLOSE_RETRY_BOUND_S = 0.3
        n = len(said)
        before = path.read_bytes()
        try:
            await c.aclose()
        finally:
            release.set()
            th.join(5)
        assert sup.done()                                      # the supervisor's _admit was cancelled
        assert path.read_bytes() == before                     # byte-identical across the whole aclose
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        late = said[n:]
        assert [b for _l, _t, b, k in late if k == PAGE_KEY] == [_body(cl._CAUSE_TIMEOUT)], late
        assert not [t for _l, t, _b, _k in late if t == INTERLOCK_TITLE], late   # no second page
        assert c._bootstrap_pending is None and c._interlock_armed is False
        c.orders.close()
    run(go())


def test_k2_a_no_write_75_row_with_a_post_probe_generation_change_during_teardown(tmp_path, monkeypatch):
    """W8 (no write, 75) after the probe; the gateway reports 1100 while the socket is torn
    down (and a status read asks again after close): no CAS, no post-probe page."""
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        await _stop(c)
        said = _says(c)
        _row_sell_latch_failed(c, monkeypatch)
        real_disconnect = ib.disconnect

        def disconnect():
            ib.errorEvent.emit(-1, 1100, "lost", None)        # a generation change at teardown
            real_disconnect()
        ib.disconnect = disconnect
        before = _path(c).read_bytes()
        n = len(said)
        gen0 = c.session.connection_generation
        await c.aclose()
        assert c.session.connection_generation != gen0       # the change really happened
        assert c.post_probe_held                               # an observer after close: held in-process
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        late = said[n:]
        assert [b for _l, _t, b, k in late if k == PAGE_KEY] == [_body(cl._CAUSE_SELL_UNSAVED)], late
        assert not [t for _l, t, _b, _k in late if t in (POST_PROBE_TITLE, INTERLOCK_TITLE)], late
        assert c._post_probe_verified is not True
    run(go())


def test_k2_a_late_clock_fault_after_the_decision_writes_nothing_and_claims_nothing(tmp_path, caplog):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_CLEAN and _rec(c)["state"] == wil.CLEAN
        before = _path(c).read_bytes()
        n = len(said)
        with caplog.at_level(logging.WARNING, logger="stock_agent.ibkr.client"):
            c.session.on_clock_fault("synthetic step")          # the real session callback
        assert c._all_writes_latch is not None                 # in-memory latch: fail closed
        assert _path(c).read_bytes() == before
        assert c._latch_retry_task is None and c.durable_hold_verified() is False
        assert said[n:] == []                                  # Risk K7: log only, no page at all
        assert ("IBKR write interlock: a hold after close was kept in-process only (no write, no page)"
                in [r.getMessage() for r in caplog.records])
        assert c.shutdown_outcome == cl.SHUTDOWN_CLEAN       # the decision stands
        c.orders.close()
    run(go())


def test_k7_once_close_began_no_write_or_pacing_admission_reaches_the_sdk(tmp_path, monkeypatch):
    """Risk K7 positive pin. In the window where close has decided but the session is not
    yet closed, and again after aclose: a new order, stop, replace, cancel and a pacing
    admission are refused before any SDK call (no frame, no cancel, no token spent)."""
    from tests.test_ibkr_entry_fence import _client
    from tests.test_ibkr_equity import req

    def stop(cid):
        return req(side="sell", type="stop", stop_price=30.0, limit_price=None, time_in_force="gtc",
                   position_intent="sell_to_close", client_order_id=cid)

    async def go():
        ib, c = await _client(tmp_path, stage=3, lot=1)
        o = await c.submit_order(stop("sa-0000000000000002"))
        said = _says(c)
        refused: dict[str, list[str]] = {}
        sdk: list[str] = []

        async def attempts(when):
            placed, cancelled = len(ib.placed), list(ib.cancelled)
            tokens = (c.session._tokens, c.session._token_t)

            async def read():
                sdk.append(when)
            for name, call in (("order", lambda: c.submit_order(req(client_order_id="sa-0000000000000003"))),
                               ("stop", lambda: c.submit_order(stop("sa-0000000000000004"))),
                               ("replace", lambda: c.replace_order(o.id, stop_price=31.0)),
                               ("cancel", lambda: c.cancel_order(o.id)),
                               ("pacing", lambda: c._req(read, "reqPositions"))):
                with pytest.raises(BrokerError) as e:
                    await call()
                refused.setdefault(name, []).append(str(e.value))
            assert len(ib.placed) == placed and ib.cancelled == cancelled and sdk == []
            assert (c.session._tokens, c.session._token_t) == tokens          # no pacing token spent

        real_session_aclose = c.session.aclose

        async def inside_close():                # close decided, the session not yet closed
            assert c.shutdown_outcome == cl.SHUTDOWN_CLEAN and not c.session._closed
            await attempts("window")
            await real_session_aclose()
        monkeypatch.setattr(c.session, "aclose", inside_close)
        await c.aclose()
        await attempts("after")
        assert all(len(v) == 2 for v in refused.values()), refused
        assert all("the client is closing; not sent" in w for w in refused["pacing"]), refused
        # no latch / interlock / shutdown page; the pre-existing order-gate refusal page for a
        # new order attempted after close is unchanged (reported, not in K7's scope)
        assert {t for _l, t, _b, _k in said} <= {"IBKR orders refused: rollback / quarantine"}, said
        c.orders.close()
    run(go())


def test_k7_a_read_waiting_for_pacing_when_close_begins_never_reaches_the_sdk(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        faults = _clock_fault_spy(c)
        said = _says(c)
        c.session._tokens = 0.0                   # the bucket is empty (as after a burst): the read waits
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not task.done() and len(c._pacing_waiters) == 1
        bucket = (c.session._tokens, c.session._token_t)        # the waiter is inside the real throttle
        await c.aclose()
        with pytest.raises(BrokerError) as e:
            await task
        await asyncio.sleep(3 / c.settings.pacing_per_s)       # well past the wait it was sleeping
        assert "the client is closing; not sent" in str(e.value) and sdk == []
        # Risk R1 / SEC-R1: no token, no token-clock advance, no clock fault, no page
        assert (c.session._tokens, c.session._token_t) == bucket
        assert faults == [] and said == [] and c._all_writes_latch is None
        assert not c._pacing_waiters and not c._pacing_cancelled     # deregistered after close-cancel
        c.orders.close()
    run(go())


def _clock_fault_spy(c):
    out: list[str] = []
    real = c.session.on_clock_fault

    def spy(why):
        out.append(why)
        real(why)
    c.session.on_clock_fault = spy
    return out


def test_k2_a_late_fill_after_the_timeout_decision_keeps_its_evidence_and_writes_no_record(tmp_path, monkeypatch):
    """Timeout decision (75): the file still says this process's RUNNING. A late fill's
    evidence is still saved (orders DB); a late W8 write-ahead failure holds in-process
    and does not FAULT the record (byte-identical)."""
    async def go():
        _ib, c = await _armed_client(tmp_path)
        at = datetime.now(timezone.utc)
        cid = c.settings.client_id
        c.orders.record_send("sa-0000000000000001", client_id=cid, submitted_at=at, qty=1,
                             sell=("SPYX", 1, 756733), symbol="SPYX", con_id=756733)
        c.orders.record_ids("sa-0000000000000001", order_id=101, perm_id=900101)
        said = _says(c)
        th, release = _held_lock(c)
        c.CLOSE_RETRY_BOUND_S = 0.3
        try:
            await c.aclose()
        finally:
            release.set()
            th.join(5)
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED
        assert _rec(c)["state"] == wil.RUNNING
        before = _path(c).read_bytes()
        n = len(said)
        got = c._latch(perm=900101, client_id=cid, order_id=101, filled=Decimal(1), terminal=True,
                       ref="sa-0000000000000001", con_id=756733)
        assert got and got["ref"] == "sa-0000000000000001"
        assert c.orders.sell_cum_latch("sa-0000000000000001")["max"] == 1       # the evidence is kept

        def wal_fails(ev):
            raise OSError(5, "Input/output error (test)")
        monkeypatch.setattr(c.orders, "_latch_wal_write", wal_fails)
        assert c._latch(perm=900101, client_id=cid, order_id=101, filled=Decimal(1), terminal=True,
                        ref="sa-0000000000000001", con_id=756733) is None
        monkeypatch.undo()
        assert c._latch_failed is True and c._interlock_hold
        assert _path(c).read_bytes() == before                 # no FAULT CAS after the decision
        late = said[n:]
        assert not [t for _l, t, _b, _k in late if t == INTERLOCK_TITLE], late
        assert not [b for _l, _t, b, k in late if k == PAGE_KEY], late
        c.orders.close()
    run(go())


def test_k2_the_owner_writes_go_through_the_close_gate():
    """Static pin (optional, welcome): every interlock-record CAS / provisioned HELD in
    client.py goes through the gate helpers; the retry worker's replace is not a CAS."""
    import inspect
    import re
    src = inspect.getsource(cl)
    raw = [m.start() for m in re.finditer(r"\bwil\.(cas|provision_held)\(", src)]
    gate = inspect.getsource(cl.IbkrClient._owner_cas) + inspect.getsource(cl.IbkrClient._owner_provision_held)
    assert len(raw) == 2 and gate.count("wil.cas(") == 1 and gate.count("wil.provision_held(") == 1, raw


# ================================================================== K3: the post-probe HELD

@pytest.mark.parametrize("form", ["temp_fsync_eio", "readback_not_exact"])
def test_k3_a_failed_post_probe_hold_is_unsaved_and_close_writes_nothing(tmp_path, monkeypatch, form):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        await _stop(c)
        said = _says(c)
        (_eio_interlock_temp if form == "temp_fsync_eio" else _peer_rewrites_after_the_cas)(monkeypatch)
        ib.errorEvent.emit(-1, 1100, "lost", None)              # the real generation change
        monkeypatch.undo()
        assert c._post_probe_hold and c._hold_unsaved is True
        assert c._own_hold_rec is None or not c._own_hold_rec.get("post_probe")
        before = _path(c).read_bytes()
        n = len(said)
        await c.aclose()
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said[n:] if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)], said[n:]
    run(go())


def test_k3_control_the_exact_post_probe_hold_is_unchanged(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        await _stop(c)
        _says(c)
        ib.errorEvent.emit(-1, 1100, "lost", None)
        assert c._hold_unsaved is False and c._own_hold_rec == _rec(c) and _rec(c).get("post_probe")
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
    run(go())


# ================================================================== K4: the typed exit on a raise

class _Startup(RuntimeError):
    pass


def _entry(world, monkeypatch, tmp_path, *, w8, exc):
    """The REAL entrypoint main() -> _serve -> the REAL StockAgentScheduler.run (its real
    _cleanup closes the real IbkrClient). Only startup() is replaced: it connects the
    client, optionally fails a real W8 write, then raises ``exc``."""
    from stock_agent import __main__ as entrypoint
    from stock_agent.config import Config
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    from stock_agent.scheduler import StockAgentScheduler
    from tests.options_support import main_config

    conf = main_config()
    conf.BROKER = "ibkr"
    box = {}

    def factory(config):
        ib, c = make()
        ib.positions = []
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        box["c"] = c
        return StockAgentScheduler(config, services=SimpleNamespace(broker=c))

    async def startup(self):
        c = self.broker
        assert await c.connect() and c._interlock_armed
        if w8:
            _row_sell_latch_failed(c, pytest.MonkeyPatch())
        raise exc
    monkeypatch.setattr(StockAgentScheduler, "startup", startup)
    monkeypatch.setattr(entrypoint, "StockAgentScheduler", factory)
    monkeypatch.setattr(entrypoint, "load_settings", lambda **k: object())
    monkeypatch.setattr(entrypoint, "configure_logging", lambda s: None)
    monkeypatch.setattr(Config, "from_settings", classmethod(lambda cls, s: conf))
    return entrypoint, conf, box


def _lock_free(conf):
    with (conf.DATA_DIR / "agent.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)           # raises if still held
        fcntl.flock(fh, fcntl.LOCK_UN)
    return True


@pytest.mark.parametrize("exc", [_Startup("synthetic startup failure"), SystemExit(3), asyncio.CancelledError()],
                         ids=["runtime_error", "system_exit_3", "cancelled"])
def test_k4_a_failed_run_after_a_w8_failure_still_exits_75(world, monkeypatch, tmp_path, caplog, capsys, exc):
    entrypoint, conf, box = _entry(world, monkeypatch, tmp_path, w8=True, exc=exc)
    capsys.readouterr()
    with caplog.at_level(logging.ERROR, logger="stock_agent.__main__"), pytest.raises(SystemExit) as got:
        entrypoint.main()
    assert got.value.code == 75 and type(got.value.code) is int          # G1: the integer only
    assert "synthetic startup failure" not in capsys.readouterr().err   # G1: no exception text printed
    assert all("synthetic startup failure" not in r.getMessage() for r in caplog.records)
    assert box["c"].shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED
    msgs = [r.getMessage() for r in caplog.records if r.name == "stock_agent.__main__"]
    assert msgs == [f"the run ended with {type(exc).__name__} after the broker's close could not confirm its "
                    "durable HOLD; exiting with the typed code"], msgs
    assert _lock_free(conf)


@pytest.mark.parametrize("exc", [_Startup("synthetic startup failure"), SystemExit(3)],
                         ids=["runtime_error", "system_exit_3"])
def test_k4_control_without_a_typed_failure_the_original_exception_is_unchanged(world, monkeypatch, tmp_path, exc):
    entrypoint, conf, box = _entry(world, monkeypatch, tmp_path, w8=False, exc=exc)
    with pytest.raises(type(exc)) as got:
        entrypoint.main()
    assert got.value is exc
    assert box["c"].shutdown_outcome == cl.SHUTDOWN_CLEAN
    assert _lock_free(conf)


# ================================================================== S1: in-session own holds

def _armed_a(data):
    """Bot start A, armed by its own re-proof of the real dress clear (start-A phase)."""
    from tests.test_ibkr_bootstrap_interlock import _boot
    return _boot(data)


async def _reproof(c):
    """A pre-probe generation change, reconciled: the real armed re-proof runs."""
    c.session.connection_generation += 1
    c.session.reconciled_generation = c.session.connection_generation
    await c._on_reconciled_admission(c.session.connection_generation)


def _fresh_refuses_own_cancel(path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    _ib2, c2 = make()
    c2.orders = SqliteOrderStore(path.parent / DB)
    try:
        why, latch = c2._fence_why(own_cancel=True)
        assert why and "own cancel refused" in why and latch is False, (why, latch)
    finally:
        c2.orders.close()


def test_s1_a_successful_pre_probe_fault_is_retired_as_fault_with_its_why(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")      # the real origin
        fault = _rec(c)
        assert fault["state"] == wil.FAULT and c._own_hold_rec == fault and c._hold_unsaved is False
        await c.aclose()
        rec = _rec(c)
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert rec["state"] == wil.FAULT and rec["retired"] is True and rec["why"] == fault["why"]
        assert ("prior" in rec) == ("prior" in fault) and rec.get("prior") == fault.get("prior")   # K8
        assert not rec.get("post_probe")
        assert not [b for _l, _t, b, k in said if k == PAGE_KEY]
        assert c._interlock_hold == "an IBKR execution could not be journaled (OSError)"   # fixed text in memory
        c.orders.close()
        _fresh_refuses_own_cancel(_path(c))
    run(go())


def test_s1_a_successful_post_probe_fault_is_retired_fault_with_the_post_probe_stamp(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        _ib, c = await _filled_probe(tmp_path)
        await _stop(c)
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        fault = _rec(c)
        assert fault["state"] == wil.FAULT and c._own_hold_rec == fault
        await c.aclose()
        rec = _rec(c)
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert rec["state"] == wil.FAULT and rec["retired"] is True and rec["why"] == fault["why"]
        assert ("prior" in rec) == ("prior" in fault) and rec.get("prior") == fault.get("prior")   # K8
        assert rec["post_probe"] is True and rec["post_probe_proof"] in ("historical", "unproved")
        assert rec["post_probe_proof_current"] is False
        assert not [b for _l, _t, b, k in said if k == PAGE_KEY]
        assert c.durable_hold_verified() is not True                 # no receipt upgraded
    run(go())


def test_s1_an_armed_re_proof_failure_is_retired_held_with_its_markers(tmp_path, dress):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        from tests.ibkr_mini_fake import Position
        from tests.test_ibkr_equity import LIVE, stock
        ib, c, _seen = await _armed_a(data)
        assert c._interlock_armed
        said = _says(c)
        ib.positions = [Position(LIVE, stock(), 1, 40.0)]       # the account is no longer empty
        await _reproof(c)
        held = wil.read_record(path)[0]
        assert not c._interlock_armed and held["state"] == wil.HELD and c._own_hold_rec == held
        assert held.get("proof_started")
        await c.aclose()
        c.orders.close()
        rec = wil.read_record(path)[0]
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert rec["state"] == wil.HELD and rec["retired"] is True
        assert rec["proof_started"] == held["proof_started"]                       # (e) marker kept
        assert rec["why"] == held["why"] and rec["prior"] == held["prior"] == wil.RUNNING      # K8
        assert all(rec.get(k) == held.get(k) for k in wil.IMMUTABLE)
        assert not [b for _l, _t, b, k in said if k == PAGE_KEY]
        _fresh_refuses_own_cancel(path)                                            # stamped-proof HELD
    run(go())


def test_s1_a_cancelled_armed_re_proof_is_retired_held_with_its_markers(tmp_path, dress, monkeypatch):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        _ib, c, _seen = await _armed_a(data)
        said = _says(c)
        entered = asyncio.Event()

        async def suspended_inventory(self):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(cl.IbkrClient, "bootstrap_inventory", suspended_inventory)
        task = asyncio.ensure_future(_reproof(c))
        await asyncio.wait_for(entered.wait(), 10)
        assert c._proof_begun
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        monkeypatch.undo()
        held = wil.read_record(path)[0]
        assert held["state"] == wil.HELD and held.get("proof_started") and c._own_hold_rec == held
        await c.aclose()
        c.orders.close()
        rec = wil.read_record(path)[0]
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert rec["state"] == wil.HELD and rec["retired"] is True and rec["proof_started"] == held["proof_started"]
        assert rec["why"] == held["why"] and rec["prior"] == held["prior"] == wil.RUNNING      # K8
        assert not [b for _l, _t, b, k in said if k == PAGE_KEY]
        _fresh_refuses_own_cancel(path)
    run(go())


def test_s1_a_wrong_read_back_at_the_origin_is_unsaved_and_close_writes_nothing(tmp_path, monkeypatch):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        _peer_rewrites_after_the_cas(monkeypatch)                  # a real peer write after the FAULT CAS
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        monkeypatch.undo()
        assert c._hold_unsaved is True and c._own_hold_rec is None
        before = _path(c).read_bytes()
        await c.aclose()
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c.orders.close()
    run(go())


def test_s1_a_record_changed_before_close_is_not_retired(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        cur = _rec(c)
        assert c._own_hold_rec == cur
        wil.cas(_path(c), cur["nonce"], wil.FAULT, expect=wil.FAULT)         # another writer, real CAS
        before = _path(c).read_bytes()
        await c.aclose()
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_NO_EVIDENCE)]
        c.orders.close()
    run(go())


def test_k8_a_first_retirement_from_own_running_keeps_the_generic_ordinary_text(tmp_path, dress):
    """Risk K8 control: the generic ordinary-hold text is for a first retirement from this
    process's own RUNNING record (a re-proof scheduled, not yet begun, when close runs)."""
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        _ib, c, _seen = await _armed_a(data)
        running = wil.read_record(path)[0]
        c.session.connection_generation += 1
        c.session.reconciled_generation = c.session.connection_generation
        task = asyncio.ensure_future(c._on_reconciled_admission(c.session.connection_generation))
        assert c._interlock_hold and not c._proof_begun and c._own_hold_rec is None
        await c.aclose()
        await task                                              # K2: finds nothing to admit
        c.orders.close()
        rec = wil.read_record(path)[0]
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert rec["state"] == wil.HELD and rec["retired"] is True and rec["prior"] == wil.RUNNING
        assert rec["why"] == "closed while bot writes were held in this process (an ordinary in-process hold)"
        assert running["state"] == wil.RUNNING and not rec.get("proof_started")
    run(go())


# ================================================================== R1 (Risk on 5ab3598)

def test_r1_a_capture_waiting_for_pacing_when_close_begins_takes_no_token_and_sends_nothing(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        faults = _clock_fault_spy(c)
        sent: list[int] = []
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._capture("reqAccountSummary", c.session.connection_generation,
                                                sent.append, lambda _rid: None))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not task.done()
        bucket = (c.session._tokens, c.session._token_t)
        await c.aclose()
        with pytest.raises(BrokerError) as e:
            await task
        await asyncio.sleep(3 / c.settings.pacing_per_s)
        assert "the client is closing; not sent" in str(e.value) and sent == [] and faults == []
        assert (c.session._tokens, c.session._token_t) == bucket and not c._pacing_waiters
        c.orders.close()
    run(go())


def test_r1_wake_order_a_a_wake_already_queued_when_close_starts_takes_no_token(tmp_path):
    """(a) The pacing sleep is DONE and the inner task's wake is queued, but it has not
    resumed when close starts: close's synchronous cancel wins; nothing after the await runs."""
    async def go():
        _ib, c = await _armed_client(tmp_path)
        faults = _clock_fault_spy(c)
        said = _says(c)
        sdk: list[int] = []
        wake = asyncio.get_running_loop().create_future()
        c.session._sleep = lambda _d: wake                # the session's own sleep seam

        async def read():
            sdk.append(1)
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not wake.done() and not task.done()
        bucket = (c.session._tokens, c.session._token_t)
        c.session._mono = (lambda real: (lambda: real() + 10.0))(c.session._mono)   # a full bucket on resume
        wake.set_result(None)                             # the wake is queued now ...
        await c.aclose()                                  # ... and close starts before it runs
        with pytest.raises(BrokerError) as e:
            await task
        assert "the client is closing; not sent" in str(e.value)
        assert sdk == [] and faults == [] and said == []
        assert (c.session._tokens, c.session._token_t) == bucket and not c._pacing_waiters
        c.orders.close()
    run(go())


def test_r1_wake_order_b_a_token_taken_before_close_is_not_refunded_and_the_caller_is_refused(tmp_path):
    """(b) The inner task resumed and took its token before close; the outer caller resumes
    only after close began: no refund, and still no SDK call."""
    async def go():
        _ib, c = await _armed_client(tmp_path)
        faults = _clock_fault_spy(c)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        wake = asyncio.get_running_loop().create_future()
        c.session._sleep = lambda _d: wake                # the session's own sleep seam
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        (inner,) = tuple(c._pacing_waiters)               # registered, waiting in the real throttle
        assert not inner.done() and not task.done()
        c.session._mono = (lambda real: (lambda: real() + 10.0))(c.session._mono)
        wake.set_result(None)
        await asyncio.sleep(0)                            # the inner task resumes and takes its token
        assert inner.done() and not task.done()           # the outer's wake is queued, not run
        after_token = (c.session._tokens, c.session._token_t)
        assert after_token[0] == c.settings.pacing_per_s - 1          # exactly one token taken
        await c.aclose()
        with pytest.raises(BrokerError) as e:
            await task
        assert "the client is closing; not sent" in str(e.value) and sdk == [] and faults == []
        assert (c.session._tokens, c.session._token_t) == after_token        # no refund, nothing more
        assert not c._pacing_waiters
        c.orders.close()
    run(go())


def test_r1_a_pacing_wait_started_after_close_began_is_refused_without_a_token(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        await c.aclose()
        bucket = (c.session._tokens, c.session._token_t)
        with pytest.raises(BrokerError) as e:
            await c._req(read, "reqPositions")
        assert "the client is closing; not sent" in str(e.value) and sdk == []
        assert (c.session._tokens, c.session._token_t) == bucket and not c.__dict__.get("_pacing_waiters")
        c.orders.close()
    run(go())


def test_r1_registry_is_empty_after_a_normal_read(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)

        async def read():
            return "ok"
        assert await c._req(read, "reqPositions") == "ok"
        assert not c._pacing_waiters and not c._pacing_cancelled
        await c.aclose()
        c.orders.close()
    run(go())


def test_r1_control_a_caller_cancelling_its_own_read_still_sees_cancelled_error(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)

        async def read():
            return None
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not c._pacing_waiters and not c._pacing_cancelled
        await c.aclose()
        c.orders.close()
    run(go())


def test_r1_a_caller_cancellation_colliding_with_close_still_propagates(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        task.cancel()                                     # the caller cancels ...
        await c.aclose()                                  # ... and close cancels the same wait
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sdk == [] and not c._pacing_waiters and not c._pacing_cancelled
        c.orders.close()
    run(go())


# ================================================================== R2 / R3 (Risk on 5ab3598)

def _interlock_read_fails_once_after(monkeypatch, path, arm):
    """A transient read failure of the REAL interlock file: the next read_text of ``path``
    after ``arm()`` turns True raises EIO once (read_record handles it as unreadable)."""
    import errno
    from pathlib import Path
    real = Path.read_text
    state = {"spent": False}

    def read_text(self, *a, **k):
        if not state["spent"] and arm() and Path(self) == Path(path):
            state["spent"] = True
            raise OSError(errno.EIO, "transient")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)
    return state


def test_r2_a_failed_first_read_back_of_the_in_flight_proof_hold_is_never_upgraded(tmp_path, dress, monkeypatch):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        _ib, c, _seen = await _armed_a(data)
        said = _says(c)
        entered = asyncio.Event()

        async def suspended_inventory(self):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(cl.IbkrClient, "bootstrap_inventory", suspended_inventory)
        task = asyncio.ensure_future(_reproof(c))
        await asyncio.wait_for(entered.wait(), 10)
        assert c._proof_begun and c._bootstrap_pending is not None
        held_written = {"v": False}
        real_cas = wil.cas

        def cas(p, nonce, state, **k):
            out = real_cas(p, nonce, state, **k)
            held_written["v"] = held_written["v"] or (state == wil.HELD and k.get("retired") is not True)
            return out
        monkeypatch.setattr(wil, "cas", cas)
        st = _interlock_read_fails_once_after(monkeypatch, path, lambda: held_written["v"])
        await c.aclose()                                    # close finds the proof in flight
        monkeypatch.undo()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        c.orders.close()
        rec = wil.read_record(path)[0]
        assert st["spent"] and rec["state"] == wil.HELD          # written; its first read-back failed
        assert c._hold_unsaved is True
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_WRITE)]
    run(go())


def test_r3_an_owed_fault_whose_own_record_was_unreadable_is_sticky_unsaved(tmp_path, monkeypatch):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        before = _path(c).read_bytes()
        st = _interlock_read_fails_once_after(monkeypatch, _path(c), lambda: True)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # the real origin
        monkeypatch.undo()
        assert st["spent"]
        assert _path(c).read_bytes() == before and _rec(c)["state"] == wil.RUNNING   # read recovered
        assert c._hold_unsaved is True and not c._interlock_armed
        why, latch = c._fence_why(own_cancel=True)                    # no own-cancel exemption
        assert why and "own cancel refused" in why and latch is False, (why, latch)
        await c.aclose()
        assert _path(c).read_bytes() == before                         # no ordinary retirement
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c.orders.close()
    run(go())


def test_r3_a_fault_on_a_foreign_record_in_a_fresh_process_is_sticky_unsaved(tmp_path):
    """A fresh process on a record it does not own (the previous process's retired FAULT):
    a fault here is not saved by this process: sticky unsaved, close writes nothing, 75."""
    from tests.test_ibkr_c_retire import _fresh
    from tests.test_ibkr_equity import connected

    async def go():
        _ib, c = await _armed_client(tmp_path)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        await c.aclose()
        c.orders.close()
        assert _rec(c)["state"] == wil.FAULT and _rec(c)["retired"] is True
        _ib2, c2 = await _fresh(tmp_path)
        await connected(c2)
        said = _says(c2)
        assert not c2._interlock_armed and c2._own_hold_rec is None
        before = _path(c2).read_bytes()
        c2._interlock_fault("an IBKR execution could not be journaled (OSError)")
        assert c2._hold_unsaved is True
        await c2.aclose()
        assert _path(c2).read_bytes() == before
        assert c2.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c2) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c2.orders.close()
    run(go())


def test_r3_a_fault_after_a_peer_changed_the_own_record_is_sticky_unsaved(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        cur = _rec(c)
        wil.cas(_path(c), cur["nonce"], wil.RUNNING, expect=wil.RUNNING)      # another writer, real CAS
        before = _path(c).read_bytes()
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        assert c._hold_unsaved is True and not c._interlock_armed
        await c.aclose()
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c.orders.close()
    run(go())


def test_r3_a_fault_on_the_own_cached_held_is_sticky_unsaved(tmp_path, dress):
    """Own non-FAULT state, the exact own cached HELD included (a re-proof failure): the
    FAULT is not verified, so close never retires it as an ordinary HELD."""
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        from tests.ibkr_mini_fake import Position
        from tests.test_ibkr_equity import LIVE, stock
        ib, c, _seen = await _armed_a(data)
        said = _says(c)
        ib.positions = [Position(LIVE, stock(), 1, 40.0)]
        await _reproof(c)
        held = wil.read_record(path)[0]
        assert held["state"] == wil.HELD and c._own_hold_rec == held and c._hold_unsaved is False
        before = path.read_bytes()
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        assert c._hold_unsaved is True
        why, latch = c._fence_why(own_cancel=True)
        assert why and "own cancel refused" in why and latch is False
        await c.aclose()
        c.orders.close()
        assert path.read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
    run(go())


def test_r3_the_sole_exception_a_second_fault_on_the_verified_own_fault(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        fault = _rec(c)
        assert fault["state"] == wil.FAULT and c._own_hold_rec == fault
        c._interlock_fault("entry freeze not saved (OSError)")                  # a second fault
        assert c._hold_unsaved is False and _rec(c) == fault
        await c.aclose()
        rec = _rec(c)
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert rec["state"] == wil.FAULT and rec["retired"] is True and rec["why"] == fault["why"]
        assert not [b for _l, _t, b, k in said if k == PAGE_KEY]
        c.orders.close()
    run(go())


def test_r3_the_exception_never_clears_a_prior_sticky_failure(tmp_path, monkeypatch):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        _peer_rewrites_after_the_cas(monkeypatch)                  # the FAULT read-back is not exact
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        monkeypatch.undo()
        assert c._hold_unsaved is True
        c._own_hold_rec = _rec(c)       # even were the current record this process's cached FAULT
        c._interlock_fault("entry freeze not saved (OSError)")
        assert c._hold_unsaved is True
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        c.orders.close()
    run(go())


# ------------------------------------------------- R3 (path None): no interlock record at all

def test_r3_path_none_a_fault_with_no_interlock_record_is_sticky_unsaved():
    async def go():
        from tests.test_ibkr_equity import connected
        _ib, c = make()                                     # an in-memory orders store: no interlock path
        await connected(c)
        assert wil.interlock_path(c.orders) is None
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        assert c._hold_unsaved is True
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
    run(go())


def test_r3_path_none_control_an_ordinary_close_without_a_fault_is_unchanged():
    async def go():
        from tests.test_ibkr_equity import connected
        _ib, c = make()
        await connected(c)
        said = _says(c)
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_UNCHANGED and said == []
    run(go())


def test_r3_path_none_after_the_decision_the_fault_stays_in_process_only():
    async def go():
        from tests.test_ibkr_equity import connected
        _ib, c = make()
        await connected(c)
        await c.aclose()
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        assert c.shutdown_outcome == cl.SHUTDOWN_UNCHANGED and c._hold_unsaved is False and said == []
        assert c._interlock_hold
    run(go())


# ================================================================== T1-T4 (Risk on 399ec33)

def test_t1_an_independent_inner_cancel_queued_before_close_still_propagates(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        faults = _clock_fault_spy(c)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        (inner,) = tuple(c._pacing_waiters)
        bucket = (c.session._tokens, c.session._token_t)
        inner.cancel()                                    # independent, not yet delivered ...
        assert task.cancelling() == 0 and inner.cancelling() == 1
        await c.aclose()                                  # ... when close runs (same loop turn)
        assert inner.cancelling() == 1                    # close added no second cancel
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sdk == [] and faults == [] and (c.session._tokens, c.session._token_t) == bucket
        assert not c._pacing_waiters and not c._pacing_cancelled
        c.orders.close()
    run(go())


def test_t1_an_independent_inner_cancel_after_close_cancelled_still_propagates(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        (inner,) = tuple(c._pacing_waiters)
        c._raw_off = True
        c._cancel_pacing_waiters()                        # close's own cancel (aclose's first lines) ...
        inner.cancel()                                    # ... then an independent one, before delivery
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sdk == [] and not c._pacing_waiters and not c._pacing_cancelled
        await c.aclose()
        c.orders.close()
    run(go())


def test_t1_a_repeated_close_relabels_nothing(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        faults = _clock_fault_spy(c)
        sdk: list[int] = []

        async def read():
            sdk.append(1)
        c.session._tokens = 0.0
        task = asyncio.ensure_future(c._req(read, "reqPositions"))
        for _ in range(3):
            await asyncio.sleep(0)
        (inner,) = tuple(c._pacing_waiters)
        bucket = (c.session._tokens, c.session._token_t)
        await asyncio.gather(c.aclose(), c.aclose())      # the second close starts before delivery
        assert inner.cancelling() == 1                    # cancelled once, by the first close only
        with pytest.raises(BrokerError) as e:
            await task
        assert "the client is closing; not sent" in str(e.value)
        assert sdk == [] and faults == [] and (c.session._tokens, c.session._token_t) == bucket
        assert not c._pacing_waiters and not c._pacing_cancelled
        await c.aclose()                                  # and a third, afterwards: no change
        assert not c._pacing_waiters and not c._pacing_cancelled
        c.orders.close()
    run(go())


async def _no_path_resting_stop():
    """An in-memory orders store (no interlock path), connected, own shares and the bot's
    own resting protective stop."""
    from tests.test_ibkr_equity import _own_shares, connected, sell
    ib, c = make()
    await connected(c)
    assert wil.interlock_path(c.orders) is None
    await _own_shares(ib, c, 3)
    stop = await c.submit_order(sell(3, cid="sa-stop-t2", typ="stop", time_in_force="gtc"))
    return ib, c, stop


def test_t2_no_path_an_unsaved_fault_refuses_the_own_cancel_and_sends_nothing():
    async def go():
        ib, c, stop = await _no_path_resting_stop()
        said = _says(c)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")
        assert c._fault_unsaved is True
        assert c._fence_why(own_cancel=True) == (
            "own cancel refused: a write-interlock fault this process owes was not saved", False)
        c._interlock_hold = None                          # even with no in-process hold text left
        assert c._fence_why(own_cancel=False) == ("a write-interlock fault this process owes was not saved", False)
        with pytest.raises(BrokerError):
            await c.cancel_order(stop.id)                 # before close
        assert ib.cancelled == []                         # nothing reached the SDK
        _wi_pages_hold_own_cancels(said)
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
    run(go())


def test_t2_control_no_path_and_no_fault_the_own_cancel_still_goes():
    async def go():
        ib, c, stop = await _no_path_resting_stop()
        assert c._fence_why(own_cancel=True) == (None, False)
        await c.cancel_order(stop.id)
        assert len(ib.cancelled) == 1
        await c.aclose()
        assert c.shutdown_outcome == cl.SHUTDOWN_UNCHANGED
    run(go())


def test_t3_a_a_verified_all_writes_hold_never_retires_a_later_unsaved_fault(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        c.hold_all_writes("synthetic proof failure")
        aw = _rec(c)
        assert c._latch_durable is True and aw["state"] == wil.HELD and wil.all_writes_held(aw)
        assert c._own_hold_rec == aw
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # own non-FAULT state
        assert c._hold_unsaved is True
        n = len(said)
        c._page_interlock("synthetic page after the unsaved fault")   # the receipt form (probe state: latched)
        (page,) = _wi_pages_hold_own_cancels(said, n)
        assert "durable HOLD verified" not in page and cl.LATCH_UNVERIFIED_TEXT in page
        before = _path(c).read_bytes()
        await c.aclose()
        assert _path(c).read_bytes() == before                             # zero writes
        assert wil.all_writes_held(_rec(c)) and not _rec(c).get("retired")
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c.orders.close()
    run(go())


def test_t3_b_an_unsaved_fault_then_a_verified_all_writes_hold_is_never_retired(tmp_path, monkeypatch):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        st = _interlock_read_fails_once_after(monkeypatch, _path(c), lambda: True)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # unsaved on RUNNING
        monkeypatch.undo()
        assert st["spent"] and c._hold_unsaved is True and _rec(c)["state"] == wil.RUNNING
        c.hold_all_writes("synthetic proof failure")                         # the real latch, after
        aw = _rec(c)
        assert c._latch_durable is True and aw["state"] == wil.HELD and wil.all_writes_held(aw)
        assert c._own_hold_rec == aw
        before = _path(c).read_bytes()
        await c.aclose()
        assert _path(c).read_bytes() == before                             # zero writes
        assert wil.all_writes_held(_rec(c)) and not _rec(c).get("retired")
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c.orders.close()
    run(go())


def test_t3_control_a_saved_fault_then_all_writes_still_retires(tmp_path):
    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        c._interlock_fault("sell evidence write failed (synthetic)")
        c.hold_all_writes("synthetic proof failure")
        cur = _rec(c)
        assert cur["state"] == wil.FAULT and wil.all_writes_held(cur) and c._hold_unsaved is False
        await c.aclose()
        rec = _rec(c)
        assert rec["state"] == wil.FAULT and rec["retired"] is True and wil.all_writes_held(rec)
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD and _exit_code(c) is None
        assert not [b for _l, _t, b, k in said if k == PAGE_KEY]
        c.orders.close()
    run(go())


def test_t3_control_an_unverified_all_writes_hold_keeps_its_own_cause(tmp_path, monkeypatch):
    from tests.test_ibkr_c_retire import _unverified_latch

    async def go():
        _ib, c = await _armed_client(tmp_path)
        said = _says(c)
        _unverified_latch(c)
        st = _interlock_read_fails_once_after(monkeypatch, _path(c), lambda: True)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # unreadable: unsaved
        monkeypatch.undo()
        assert st["spent"] and c._hold_unsaved is True
        before = _path(c).read_bytes()
        await c.aclose()
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_AW_UNSAVED)]
        c.orders.close()
    run(go())


def _wi_pages_hold_own_cancels(said, start=0):
    """Security T4: every write-interlock page after the unsaved fault says own cancels are
    held too, never that they still go."""
    pages = [b for _l, _t, b, k in said[start:] if k == "write-interlock"]
    assert all("own cancels still go" not in b for b in pages), pages
    assert all("own cancels are held too" in b for b in pages), pages
    return pages


@pytest.mark.parametrize("ending", ["good_inventory", "cancelled_admit"])
def test_t4_an_unsaved_fault_during_a_re_proof_never_re_arms(tmp_path, dress, monkeypatch, ending):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")

    async def go():
        from tests.test_ibkr_equity import req
        ib, c, _seen = await _armed_a(data)
        said = _says(c)
        entered, gate = asyncio.Event(), asyncio.Event()
        real_inventory = cl.IbkrClient.bootstrap_inventory

        async def suspended_inventory(self):
            entered.set()
            await gate.wait()
            return await real_inventory(self)              # then the real, good proof
        monkeypatch.setattr(cl.IbkrClient, "bootstrap_inventory", suspended_inventory)
        task = asyncio.ensure_future(_reproof(c))
        await asyncio.wait_for(entered.wait(), 10)
        assert c._proof_begun and c._bootstrap_pending is not None
        before = path.read_bytes()
        st = _interlock_read_fails_once_after(monkeypatch, path, lambda: True)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # unreadable: unsaved
        assert st["spent"] and path.read_bytes() == before
        assert c._hold_unsaved is True
        if ending == "good_inventory":
            gate.set()
            await asyncio.wait_for(task, 10)               # the real _admit runs to its end
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert path.read_bytes() == before                 # never CAS-moved to RUNNING (nor anything)
        assert not c._interlock_armed and c._interlock_hold and c.__dict__["_armed_once"] is True
        assert c._bootstrap_pending is None
        c.session.connection_generation += 1               # a later reconciled generation: no proof
        c.session.reconciled_generation = c.session.connection_generation
        assert c._on_reconciled_admission(c.session.connection_generation) is None
        assert path.read_bytes() == before and c._bootstrap_pending is None
        why, _l = c._fence_why(own_cancel=True)
        assert why and why.startswith("own cancel refused")        # (the stamped proof refuses first)
        assert c._fence_why(own_cancel=False)[0]
        with pytest.raises(BrokerError):
            await c.submit_order(req(client_order_id="sa-t4"))
        c._page_interlock("synthetic page after the unsaved fault")
        assert _wi_pages_hold_own_cancels(said)
        await c.aclose()
        c.orders.close()
        assert path.read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l2, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
    run(go())


def test_t4_a_reconnect_after_an_unsaved_fault_never_re_arms(tmp_path, monkeypatch):
    async def go():
        from tests.test_ibkr_equity import req
        ib, c = await _armed_client(tmp_path)
        said = _says(c)
        before = _path(c).read_bytes()
        st = _interlock_read_fails_once_after(monkeypatch, _path(c), lambda: True)
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # unreadable: unsaved
        monkeypatch.undo()
        assert st["spent"] and c._fault_unsaved is True and not c._interlock_armed
        hold = c._interlock_hold
        ib.disconnect()                                    # a gateway restart ...
        assert await c.connect()                           # ... and the real reconnect (_arm_interlock + admission)
        assert _path(c).read_bytes() == before and _rec(c)["state"] == wil.RUNNING
        assert not c._interlock_armed and c._bootstrap_pending is None and c._interlock_hold == hold
        assert c._fence_why(own_cancel=True) == (
            "own cancel refused: a write-interlock fault this process owes was not saved", False)
        with pytest.raises(BrokerError):
            await c.submit_order(req(client_order_id="sa-t4b"))
        _wi_pages_hold_own_cancels(said)
        await c.aclose()
        assert _path(c).read_bytes() == before
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
        c.orders.close()
    run(go())


def test_t4_the_transport_retry_never_admits_after_an_unsaved_fault(tmp_path, dress):
    """The admission-transport-failure path keeps the pending record for a retry; an unsaved
    fault lands; the retry (a real reconnect) never reaches an admission or a RUNNING CAS."""
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    path = data / (DB + ".write-interlock")
    before = path.read_bytes()

    async def go():
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        ib.fail_connect = 99
        c.orders = SqliteOrderStore(data / DB)
        said = _says(c)
        assert not await c.connect()
        assert path.read_bytes() == before and c._bootstrap_pending is not None     # kept for the retry
        c._interlock_fault("an IBKR execution could not be journaled (OSError)")   # CLEARED: not own: unsaved
        assert c._fault_unsaved is True and c._bootstrap_pending is None
        ib.fail_connect = 0
        await c.connect()                                                   # the retry
        assert path.read_bytes() == before and not c._interlock_armed and c._interlock_hold
        assert c._bootstrap_pending is None
        assert c._fence_why(own_cancel=True)[0].startswith("own cancel refused")
        assert c._fence_why(own_cancel=False)[0]
        _wi_pages_hold_own_cancels(said)
        await c.aclose()
        c.orders.close()
        assert path.read_bytes() == before                                  # not burned either
        assert c.shutdown_outcome == cl.SHUTDOWN_HELD_WRITE_FAILED and _exit_code(c) == 75
        assert [b for _l, _t, b, k in said if k == PAGE_KEY] == [_body(cl._CAUSE_HOLD_UNSAVED)]
    run(go())
