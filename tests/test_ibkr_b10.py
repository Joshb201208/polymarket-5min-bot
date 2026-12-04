"""B10 (lead closed list on B9 8a185a8). Synthetic data only (U0000001 / DU0000001, 0000-padded ids).

Every test here pins one B10 ruling or one Risk / Security / Test finding on B9 by BEHAVIOUR:
the incident page path (``stock_agent.incident_delivery``), its AlertService partition, the
real reporters' typed incident sends (httpx MockTransport, no network), the scheduler's
shutdown order and idempotent start, the engine's two episode-reset sites and the operator's
bounded incident pass.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import types

import httpx
import pytest

from tests.test_ibkr_b7 import (_FKEY, _FTITLE, _Clock, _flush, _NoDiscord, _NoTg, _Out, _persist, _sched,
                                _Sink, _svc2, _svc_unclaimed, _Tg)
from tests.test_ibkr_equity import run


def _inc_mod():
    import stock_agent.incident_delivery as m
    return m


def _store(tmp_path):
    p = tmp_path / "alert_incidents.json"
    return json.loads(p.read_text()) if p.exists() else None


def _ids(tmp_path):
    d = _store(tmp_path)
    return [] if d is None else [x["id"] for x in d["items"]]


def _reopen(tmp_path, sink=None, tg=None, clock=None):
    return _svc2(tmp_path, sink or _Sink([False]), tg or _NoTg(), clock or _Clock())


async def _on_loop(svc, fn):
    """Run ``fn`` with the drain task attached (then stopped: the final save)."""
    svc.start_incident_delivery()
    try:
        r = fn()
        if asyncio.iscoroutine(r):
            r = await r
        return r
    finally:
        await svc.stop_incident_delivery()


class _Flaky(_Sink):
    """Discord failing for the first ``n`` calls on one description, True otherwise."""

    def __init__(self, bad_body, n=10 ** 9):
        super().__init__([True])
        self.bad_body, self.n = bad_body, n

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        d = embeds[0]["description"]
        self.calls.append(d)
        if d.startswith(self.bad_body) and self.n > 0:
            self.n -= 1
            return SendOutcome(ok=False, status_code=500, error="x")
        return SendOutcome(ok=True)


# ================================================================ Test T-a / Risk 7: owed notice

def test_b10_ta_both_queues_full_then_capacity_returns_the_full_notice_goes_exactly_once(tmp_path):
    m = _inc_mod()
    clock, sink = _Clock(), _Sink([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.config.ALERT_OUTBOX_MAX_ITEMS = 1
    svc.alert("warning", "Ordinary", "ordinary fills the queue", key="ord-0")     # ordinary queue full
    svc.incidents.cap = 1
    s = _sched(svc)
    run(s._alert("critical", _FTITLE, "first page", key=_FKEY))
    results = [svc.alert("critical", _FTITLE, f"newer page {i}", key=f"probe-stop:sa-probe-{i + 2:012d}")
               for i in range(3)]
    assert results == [m.Admission.REFUSED] * 3                       # REFUSED(FULL), visibly
    assert m.DEGRADED_FULL in svc.incidents.causes
    assert [it.event.body for it in svc.incidents._notices.values()] == [m.DEGRADED_FULL_TEXT]  # owed
    assert not [it for it in svc.outbox if it.event.body == m.DEGRADED_FULL_TEXT]
    run(svc.incidents.drain())                                       # the incident sink is down
    assert [it.event.body for it in svc.incidents._notices.values()] == [m.DEGRADED_FULL_TEXT]  # still owed
    failed = sink.calls.count(m.DEGRADED_FULL_TEXT)                  # the attempt that was not acked
    sink.results = [True]                                            # capacity / health returns
    run(svc.flush())                                                 # the ordinary queue drains
    for _ in range(6):
        clock.advance(16)
        svc.alert("critical", _FTITLE, "refused again while owed", key="probe-stop:sa-probe-000000000009")
        run(_flush(svc))
    sent = sink.calls.count(m.DEGRADED_FULL_TEXT) - failed
    queued = [it for it in svc.outbox if it.event.body == m.DEGRADED_FULL_TEXT]
    # B12 lead R-N1 item 3: only ever on the incident path: exactly once, never the ordinary queue
    assert sent == 1 and queued == [], (sent, queued)
    assert svc.incidents._notices == {}


def test_b10_ta_the_owed_notice_never_depends_on_ordinary_capacity(tmp_path):
    m = _inc_mod()
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.config.ALERT_OUTBOX_MAX_ITEMS = 1
    svc.alert("warning", "Ordinary", "never drained", key="ord-0")   # ordinary stays full forever
    svc.incidents.cap = 0
    assert svc.alert("critical", _FTITLE, "refused", key=_FKEY) is m.Admission.REFUSED
    run(svc.incidents.drain())
    assert sink.calls == [m.DEGRADED_FULL_TEXT]                      # carried by this path's sinks
    assert [it.event.body for it in svc.outbox] == ["never drained"]  # nothing evicted


# ================================================================ Test T-b / S-B9-4a: shutdown boundary

def test_b10_tb_a_worker_page_handed_over_after_the_final_iteration_is_persisted_by_cleanup(tmp_path):
    m = _inc_mod()
    clock, sink = _Clock(), _Sink([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    got = []

    async def go():
        svc.start_incident_delivery()
        await asyncio.sleep(0)
        # B12 lead R-N1 item 5: a session worker hands one page over while OPEN and the stop
        # begins before the loop ingests it: the final ingest + final save persist it
        th = threading.Thread(target=lambda: got.append(svc.alert(
            "critical", "IBKR: every write held", "held at the boundary", key="ibkr:all-writes-held")))
        th.start()
        th.join()
        assert svc.incidents._q.qsize() == 1 and svc.incidents.items == []
        await svc.stop_incident_delivery()
    run(go())
    assert got == [m.Admission.QUEUED_NOT_DURABLE] and bool(got[0]) is True and got[0].durable is False
    saved = _store(tmp_path)
    assert [d["body"] for d in saved["items"]] == ["held at the boundary"]   # the cleanup save
    again = _reopen(tmp_path)
    assert [it.event.body for it in again.incidents.items] == ["held at the boundary"]


def test_b10_tb_the_scheduler_closes_the_broker_before_the_final_incident_save(tmp_path):
    from stock_agent.scheduler import StockAgentScheduler
    clock, sink = _Clock(), _Sink([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    order = []

    class _Broker:
        async def aclose(self):
            order.append("broker")
            # the broker's session worker emits its last page while closing
            th = threading.Thread(target=lambda: svc.alert("critical", "IBKR: every write held",
                                                           "last worker page", key="ibkr:all-writes-held"))
            th.start()
            th.join()

    async def _alert(*a, **k):
        return None

    async def go():
        holder = types.SimpleNamespace(
            alerts=svc, broker=_Broker(), _job_tasks={}, _telemetry_task=None, _order_task=None,
            _options_task=None, engine=None, _state_ready=True, _pending_ledger_alerts=set(),
            store=types.SimpleNamespace(close=lambda: None), shutdown=lambda: None,
            _publish_runtime=lambda: None, _alert=_alert)
        real_stop = svc.stop_incident_delivery

        async def stop():
            order.append("incidents")
            await real_stop()
        svc.stop_incident_delivery = stop
        holder._cleanup_incident_delivery = types.MethodType(StockAgentScheduler._cleanup_incident_delivery, holder)
        svc.start_incident_delivery()
        await StockAgentScheduler._cleanup(holder)
    run(go())
    assert order == ["broker", "incidents"]
    assert [d["body"] for d in _store(tmp_path)["items"]] == ["last worker page"]


def test_b10_schedule_notifications_starts_the_drain_idempotently(tmp_path):
    from stock_agent.scheduler import StockAgentScheduler
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)

    async def tick():
        return None

    async def go():
        holder = types.SimpleNamespace(alerts=svc, _telemetry_task=None)
        holder._notification_tick = tick
        StockAgentScheduler._schedule_notifications(holder)
        first = svc.incidents._task
        await asyncio.sleep(0)
        StockAgentScheduler._schedule_notifications(holder)
        assert svc.incidents._task is first and svc.incidents.running      # no second drain
        first.cancel()
        await asyncio.sleep(0)
        StockAgentScheduler._schedule_notifications(holder)                # a dead drain restarts
        assert svc.incidents._task is not first and svc.incidents.running
        await svc.stop_incident_delivery()
    run(go())


# ================================================================ N5b / N5c / S-B9-4a: off-loop

def test_b10_n5b_no_loop_admission_is_memory_only_and_start_saves_it_first(tmp_path):
    m = _inc_mod()
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    r = svc.alert("critical", _FTITLE, "pre-start page", key=_FKEY)
    assert r is m.Admission.QUEUED_NOT_DURABLE and r.durable is False
    assert m.DEGRADED_NOT_RUNNING in svc.incidents.causes and _store(tmp_path) is None
    saves = []
    real = svc.incidents._save
    svc.incidents._save = lambda: (saves.append(svc.incidents._task), real())[1]

    async def go():
        svc.start_incident_delivery()
        assert saves and saves[0] is None                       # saved BEFORE the drain task exists
        assert _ids(tmp_path) == [svc.incidents.items[0].event.event_id]
        await svc.stop_incident_delivery()
    run(go())
    assert m.DEGRADED_NOT_RUNNING not in svc.incidents.causes or svc.incidents.items


def test_b10_n5b_on_the_loop_thread_stored_means_on_disk(tmp_path):
    m = _inc_mod()
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    out = {}

    async def go():
        svc.start_incident_delivery()
        out["r"] = svc.alert("critical", _FTITLE, "loop page", key=_FKEY)
        out["disk"] = _ids(tmp_path)                    # read BEFORE anything else runs (a kill here)
        svc.incidents._task.cancel()
        svc.incidents._task = None
    run(go())
    assert out["r"] is m.Admission.STORED and out["r"].durable is True
    fresh = _reopen(tmp_path)                           # a new process after the kill
    assert out["disk"] == [it.event.event_id for it in fresh.incidents.items]
    assert [it.event.body for it in fresh.incidents.items] == ["loop page"]


def test_b10_n5b_a_worker_enqueue_returns_without_waiting_for_a_slow_fsync(tmp_path, monkeypatch):
    m = _inc_mod()
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    real_fsync = os.fsync
    slow = threading.Event()

    def fsync(fd):
        if slow.is_set():
            time.sleep(0.6)
        return real_fsync(fd)
    monkeypatch.setattr(m.os, "fsync", fsync)
    took = []

    async def go():
        svc.start_incident_delivery()
        slow.set()

        def worker():
            t0 = time.monotonic()
            took.append((svc.alert("critical", "IBKR: every write held", "worker page",
                                   key="ibkr:all-writes-held"), time.monotonic() - t0))
        th = threading.Thread(target=worker)
        th.start()
        while th.is_alive():
            await asyncio.sleep(0.01)
        for _ in range(300):
            await asyncio.sleep(0.01)
            if svc.incidents.items and svc.incidents.items[0].durable:
                break
        slow.clear()
        await svc.stop_incident_delivery()
    run(go())
    (r, dt), = took
    assert r is m.Admission.QUEUED_NOT_DURABLE and dt < 0.25, dt      # never waits for disk I/O
    assert [d["body"] for d in _store(tmp_path)["items"]] == ["worker page"]


def test_b10_n5b_a_late_durable_save_raises_the_write_cause(tmp_path):
    m = _inc_mod()
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)

    async def go():
        svc.start_incident_delivery()
        # B12 lead R-N2: the worker does no I/O and no timer watches it; the owner loop ingests
        # the hand-over and its save fails: the WRITE cause, the page kept not durable
        real_replace = m.os.replace

        def no_replace(*a, **k):
            raise OSError("synthetic")
        m.os.replace = no_replace
        try:
            th = threading.Thread(target=lambda: svc.alert("critical", "IBKR: every write held", "w",
                                                           key="ibkr:all-writes-held"))
            th.start()
            th.join()
            for _ in range(5):
                await asyncio.sleep(0)
        finally:
            m.os.replace = real_replace
        assert m.DEGRADED_WRITE in svc.incidents.causes
        assert [it.durable for it in svc.incidents.items] == [False]
        svc.incidents._task.cancel()
        svc.incidents._task = None
    run(go())


def test_b10_n5c_a_worker_thread_never_mutates_alert_service_state(tmp_path):
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    calls = []
    real = svc._record_journal
    svc._record_journal = lambda *a, **k: (calls.append(threading.get_ident()), real(*a, **k))[1]
    before = (list(svc.outbox), dict(svc.active_keys))
    th = threading.Thread(target=lambda: svc.alert("critical", "IBKR: every write held", "w",
                                                   key="ibkr:all-writes-held"))
    th.start()
    th.join()
    assert calls == [] and (list(svc.outbox), dict(svc.active_keys)) == before   # deferred
    # B12 lead R-N1 item 5: the worker only put_nowait()s into the ONE bounded hand-over; it
    # mutates no incident state either (admission happens on the owner thread)
    assert svc.incidents.items == [] and svc.incidents._q.qsize() == 1
    run(svc.incidents.drain())                                  # the owner runs the deferred work
    assert [it.event.key for it in svc.incidents.items] == ["ibkr:all-writes-held"]
    assert calls and set(calls) == {threading.get_ident()}
    assert not [k for k in svc.active_keys if k.startswith(("ibkr:", "probe-stop:"))]


def test_b10_n5_one_incident_service_under_a_first_use_race(tmp_path):
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    svc.__dict__.pop("_incidents", None)
    seen, gate = [], threading.Barrier(8)

    def grab():
        gate.wait()
        seen.append(id(svc.incidents))
    ths = [threading.Thread(target=grab) for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert len(set(seen)) == 1


# ================================================================ N6 / S-B9-4b: cross-process

_HOLD_LOCK = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(float(sys.argv[2]))
"""


def test_b10_n6_a_second_process_holding_the_old_lock_file_never_delays_the_owners_save(tmp_path):
    """B11 (lead R-G3): the merge lock is deleted; the single owner (agent.lock) is the only
    writer. A process holding the old ``alert_incidents.lock`` never bounds or fails the save.
    (B10: the save waited FLOCK_LOOP_BOUND_S, failed with WRITE and kept the page.)"""
    m = _inc_mod()
    clock = _Clock()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    svc.alert("critical", _FTITLE, "contended page", key=_FKEY)
    p = subprocess.Popen([sys.executable, "-c", _HOLD_LOCK, str(tmp_path / "alert_incidents.lock"), "3"],
                         stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        t0 = time.monotonic()
        ok = svc.incidents._save()
        dt = time.monotonic() - t0
    finally:
        p.kill()
        p.wait()
    assert ok is True and dt < 0.4, dt
    assert m.DEGRADED_WRITE not in svc.incidents.causes and len(_ids(tmp_path)) == 1


def test_b10_n6_a_non_owner_never_reads_writes_or_sends_and_never_clobbers_the_owner(tmp_path):
    """B11 (lead R-G3): no union merge. A second instance on the same DATA_DIR that is not the
    owner (the operator CLI on an offline verb) REFUSES (NOT_OWNER) and never touches the
    store. (B10: both instances merged their items into one file.)"""
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    m = _inc_mod()
    clock = _Clock()
    a = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
    a.alert("critical", _FTITLE, "bot page", key=_FKEY)
    _persist(a)
    before = (tmp_path / "alert_incidents.json").read_bytes()
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    sink_b = _Sink([True])
    b = AlertService(cfg, discord=sink_b, telegram=_NoTg(), outbox_path=tmp_path / "outbox.json", clock=clock)
    assert b.incidents.is_owner is False
    assert not b.alert("critical", "IBKR: write interlock", "operator page", key="ibkr:write-interlock")
    assert m.DEGRADED_NOT_OWNER in b.incidents.causes and b.incidents.items == []
    assert b.incidents._save() is False
    run(b.incidents.drain())
    assert sink_b.calls == [] and (tmp_path / "alert_incidents.json").read_bytes() == before
    a.alert("critical", _FTITLE, "second bot page", key="probe-stop:sa-probe-000000000002")
    _persist(a)
    assert sorted(d["body"] for d in _store(tmp_path)["items"]) == ["bot page", "second bot page"]


def test_b10_n6_a_retired_page_is_not_resurrected_by_the_merge(tmp_path):
    clock = _Clock()
    sink = _Sink([True])
    a = _svc2(tmp_path, sink, _NoTg(), clock)
    a.alert("critical", _FTITLE, "delivered page", key=_FKEY)
    _persist(a)
    run(a.incidents.drain())
    assert a.incidents.items == [] and _ids(tmp_path) == []
    a.incidents._save()
    assert _ids(tmp_path) == []


def test_b10_p6_the_retired_set_merge_lock_and_adoption_are_gone(tmp_path):
    """B11 (lead R-G3): the retired-id set (B10 P6 bound), the merge, the adoption and the store
    lock are deleted; a save never creates the old lock file."""
    m = _inc_mod()
    for name in ("RETIRED_BOUND", "FLOCK_LOOP_BOUND_S"):
        assert not hasattr(m, name), name
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    for name in ("_retired", "_retired_set", "_remember_retired", "_merge", "_adopt", "_flock", "lock_path"):
        assert not hasattr(svc.incidents, name), name
    svc.alert("critical", _FTITLE, "one page", key=_FKEY)
    assert svc.incidents._save() is True
    assert not (tmp_path / "alert_incidents.lock").exists()


# ================================================================ N1 / S-B9-1 / Risk 5: writer = reader

@pytest.mark.parametrize("ch", ["\u2014", "\U0001f600"])
def test_b10_s1a_thirty_two_wide_bodies_write_a_store_the_reader_loads(tmp_path, ch):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    res = [svc.alert("critical", _FTITLE, f"{i:02d} " + ch * 1100, key=f"probe-stop:sa-probe-{i:012d}")
           for i in range(m.MAX_ITEMS)]
    _persist(svc)
    size = (tmp_path / "alert_incidents.json").stat().st_size
    assert size <= m.MAX_FILE_BYTES
    again = _reopen(tmp_path)
    n_ok = sum(1 for r in res if r)
    assert len(again.incidents.items) == n_ok and n_ok >= 1
    assert m.DEGRADED_STORE not in again.incidents.causes
    for it in again.incidents.items:
        assert m.json_bytes(it.event.body) <= m.MAX_BODY_BYTES and len(it.event.body) <= m.MAX_PERSISTED_TEXT


def test_b10_s1a_lone_surrogates_are_scrubbed_and_round_trip(tmp_path):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.alert("critical", "T \ud800", "body \udfff end", key=_FKEY)
    _persist(svc)
    again = _reopen(tmp_path)
    (it,) = again.incidents.items
    it.event.body.encode("utf-8")
    it.event.title.encode("utf-8")
    assert "\ud800" not in it.event.title and "\udfff" not in it.event.body
    assert m.DEGRADED_STORE not in again.incidents.causes


def test_b10_s1b_an_over_long_key_never_poisons_the_store(tmp_path):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "valid page", key=_FKEY)
    assert svc.alert("critical", _FTITLE, "long key page", key="probe-stop:" + "x" * 130)
    _persist(svc)
    again = _reopen(tmp_path)
    keys = [it.event.key for it in again.incidents.items]
    assert len(keys) == 2 and keys[0] == _FKEY and all(1 <= len(k) <= m.MAX_KEY for k in keys)
    assert m.DEGRADED_STORE not in again.incidents.causes


@pytest.mark.parametrize("bad", ["", "x" * 65, "risk\n", "r\u00e9sk"])
def test_b10_s1b_an_invalid_channel_key_uses_the_default_route_and_saves(tmp_path, bad):
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "page", key=_FKEY, channel_key=bad)
    (it,) = svc.incidents.items
    assert it.route == "risk" and it.event.body.endswith(_inc_mod().DETAILS_SUFFIX)
    _persist(svc)
    assert [x.route for x in _reopen(tmp_path).incidents.items] == ["risk"]


def test_b10_s1_the_writer_never_replaces_the_store_with_a_file_the_reader_rejects(tmp_path, monkeypatch):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    svc.alert("critical", _FTITLE, "good page", key=_FKEY)
    _persist(svc)
    good = (tmp_path / "alert_incidents.json").read_bytes()
    svc.alert("critical", _FTITLE, "second page", key="probe-stop:sa-probe-000000000002")
    monkeypatch.setattr(m, "MAX_FILE_BYTES", len(good) + 10)      # the next encoding is over the bound
    assert svc.incidents._save() is False
    assert (tmp_path / "alert_incidents.json").read_bytes() == good      # the committed store kept
    assert m.DEGRADED_WRITE in svc.incidents.causes and len(svc.incidents.items) == 2


def test_b10_s1_save_load_save_is_byte_identical(tmp_path):
    clock = _Clock()
    sink = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="rate_limited")
    svc = _svc2(tmp_path, sink, _Tg([False]), clock)
    for i in range(5):
        svc.alert("critical", _FTITLE, f"page {i} \u2014 x", key=f"probe-stop:sa-probe-{i:012d}")
    _persist(svc)
    run(svc.incidents.drain())
    svc.incidents._save()
    one = (tmp_path / "alert_incidents.json").read_bytes()
    # B12 lead R-N3: the SAME route configuration (a changed name set holds every record) and
    # lead R-N1 item 2: the store is loaded inside the owner claim, after the clock seam is set
    again = _svc_unclaimed(tmp_path, _Sink([False]), _Tg([False]), clock)
    again.incidents._boot = svc.incidents._boot
    again.incidents._mono = svc.incidents._mono
    again.claim_incident_owner()                                # load
    again.incidents._dirty = True
    again.incidents._save()
    assert (tmp_path / "alert_incidents.json").read_bytes() == one


def test_b10_risk5_a_huge_attempt_count_never_overflows_the_backoff():
    m = _inc_mod()
    assert [m.backoff_s(n) for n in (1, 2, 3)] == [15.0, 30.0, 60.0]
    for n in (7, 1025, 10 ** 6, 10 ** 18):
        assert m.backoff_s(n) == m.BACKOFF_MAX_S


def test_b10_risk5_a_both_done_snapshot_is_retired_on_load_without_a_new_ack(tmp_path):
    clock = _Clock()
    d, tg = _Sink([True]), _Tg([False])
    svc = _svc2(tmp_path, d, tg, clock)
    svc.alert("critical", _FTITLE, "both sinks page", key=_FKEY)
    _persist(svc)
    run(svc.incidents.drain())
    doc = _store(tmp_path)
    doc["items"][0]["telegram_done"] = True                     # the legitimate intermediate snapshot
    (tmp_path / "alert_incidents.json").write_text(json.dumps(doc))
    os.chmod(tmp_path / "alert_incidents.json", 0o600)
    d2, tg2 = _Sink([True]), _Tg([True])
    again = _svc2(tmp_path, d2, tg2, clock)
    assert again.incidents.items == [] and d2.calls == [] and tg2.calls == []
    assert not again.incidents._acked


# ================================================================ N3 / S-B9-1c / Risk 1: clocks

_MONO0 = 1_000.0          # a small monotonic origin (a real boot's monotonic clock; the store bound is 1e18 ns)


def _rate_svc(tmp_path, *, boot, wall_shift_s, wait=600.0, dl_left_s=None, own_boot=None):
    """A store with one Discord rate entry; the reader's monotonic clock starts at _MONO0."""
    from datetime import timedelta

    from stock_agent.incident_delivery import _iso
    from tests.test_ibkr_b7 import _doc, _good_item
    clock = _Clock()
    t0 = clock().timestamp()
    left = dl_left_s if dl_left_s is not None else wait
    entry = {"boot_id": boot, "mono_deadline_ns": int(round((_MONO0 + left) * 1e9)), "wait_s": wait,
             "not_before_at": _iso(clock() + timedelta(seconds=wait + wall_shift_s))}
    p = tmp_path / "alert_incidents.json"
    p.write_text(_doc([_good_item()], {"discord:risk": entry}))
    os.chmod(p, 0o600)
    # B12 lead R-N1 item 2: the store is loaded inside the owner claim (the seam set first)
    svc = _svc_unclaimed(tmp_path, _Sink([False]), _NoTg(), clock)
    svc.incidents._mono = lambda: _MONO0 + clock().timestamp() - t0
    svc.incidents._boot = own_boot
    svc.claim_incident_owner()
    return svc


@pytest.mark.parametrize("shift", [2.0, 86_400.0 * 3, -86_400.0 * 3])
def test_b10_s1c_a_wall_clock_step_never_drops_the_store_and_never_shortens_the_wait(tmp_path, shift):
    m = _inc_mod()
    svc = _rate_svc(tmp_path, boot="0000ffff-0000", wall_shift_s=shift, own_boot="0000aaaa-0001")
    assert len(svc.incidents.items) == 1 and m.DEGRADED_STORE not in svc.incidents.causes
    st = svc.incidents._sinks_state["discord:risk"]
    assert st.rate_at - svc.incidents._mono() == pytest.approx(600.0)    # the FULL wait, never less


def test_b10_n3_same_boot_restores_the_remaining_monotonic_wait(tmp_path):
    svc = _rate_svc(tmp_path, boot="0000aaaa-0001", wall_shift_s=-500.0, dl_left_s=120.0, own_boot="0000aaaa-0001")
    assert len(svc.incidents.items) == 1
    st = svc.incidents._sinks_state["discord:risk"]
    assert st.rate_at - svc.incidents._mono() == pytest.approx(120.0)


def test_b10_merge_never_extends_this_processes_own_rate_wait(tmp_path):
    clock = _Clock()
    sink = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="rate_limited")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "rate page", key=_FKEY)
    _persist(svc)
    run(svc.incidents.drain())
    at = svc.incidents._sinks_state["discord:risk"].rate_at
    for _ in range(20):
        clock.advance(10)
        svc.incidents._dirty = True
        svc.incidents._save()
        svc.alert("critical", _FTITLE, f"more {_}", key=f"probe-stop:sa-probe-{_ + 5:012d}")
        svc.incidents._save()
    assert svc.incidents._sinks_state["discord:risk"].rate_at == at
    clock.advance(600 - 200 + 1)
    run(svc.incidents.drain())
    assert len(sink.calls) >= 2


@pytest.mark.parametrize("n", [17, 40])
def test_b10_p1b_more_than_max_sinks_are_never_sliced_and_logged_by_count_only(tmp_path, n, caplog):
    m = _inc_mod()
    from tests.test_ibkr_b7 import _doc, _good_item
    from stock_agent.incident_delivery import _iso
    clock = _Clock()
    entry = {"boot_id": "0000ffff-0000", "mono_deadline_ns": 1, "wait_s": 60.0, "not_before_at": _iso(clock())}
    sinks = {f"discord:c{i:02d}": dict(entry) for i in range(n)}
    sinks[f"discord:c{n - 1:02d}"]["wait_s"] = 900.0           # the LAST (sorted) one is the longest
    sinks["unknown route!"] = dict(entry)
    p = tmp_path / "alert_incidents.json"
    p.write_text(_doc([_good_item()], sinks))
    os.chmod(p, 0o600)
    with caplog.at_level("ERROR"):
        svc = _svc2(tmp_path, _Sink([False]), _NoTg(), clock)
        assert len(svc.incidents.items) == 1
    # B12 lead R-N1 item 2 / R-N4: never sliced: no configured route has these names, so every
    # one of their floors gates ALL Discord routes (the longest wins); only the bad name dropped
    assert set(svc.incidents._sinks_state) == {m.DISCORD_GLOBAL}
    assert svc.incidents._sinks_state[m.DISCORD_GLOBAL].rate_at == pytest.approx(clock().timestamp() + 900.0)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "1 unknown sink entry ignored" in text and "c16" not in text and "c00" not in text
    assert m.DEGRADED_STORE not in svc.incidents.causes


@pytest.mark.parametrize("sinks", [[], "x", {"discord:risk": {"boot_id": "0000-x"}}])
def test_b10_p1b_a_malformed_sink_section_keeps_the_items_with_the_store_cause(tmp_path, sinks):
    m = _inc_mod()
    from tests.test_ibkr_b7 import _good_item
    p = tmp_path / "alert_incidents.json"
    p.write_text(json.dumps({"version": m.STORE_VERSION, "items": [_good_item()], "sinks": sinks, "notices": []}))
    os.chmod(p, 0o600)
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert len(svc.incidents.items) == 1 and m.DEGRADED_STORE in svc.incidents.causes


# ================================================================ M1 / Risk 1-2 / S-B9-2: per-sink

def _discord_reporter(handler):
    from stock_agent.config import Config
    from stock_agent.discord_alerts import DiscordReporter
    cfg = Config()
    cfg.DISCORD_BOT_TOKEN = "synthetic-" + "0" * 8
    cfg.DISCORD_CHANNELS = {"risk": "1000000000000000001"}
    r = DiscordReporter(cfg)
    r._client_token = r.token
    r._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return r


def _telegram_reporter(handler):
    from stock_agent.config import Config
    from stock_agent.telegram_alerts import TelegramReporter
    cfg = Config()
    cfg.TELEGRAM_BOT_TOKEN = "0000001:" + "s" * 12
    cfg.TELEGRAM_CHAT_ID = "-1000000000001"
    r = TelegramReporter(cfg)
    r._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return r


@pytest.mark.parametrize("body,header,want", [({}, "600", 600.0), ({"retry_after": 2.5}, "600", 600.0),
                                              ({"retry_after": 600}, None, 600.0)])
def test_b10_risk1_the_real_discord_reporter_reads_body_and_header_retry_after(body, header, want):
    m = _inc_mod()
    posts = []

    def h(req):
        posts.append(req)
        return httpx.Response(429, json=body, headers={"Retry-After": header} if header else {})
    r = _discord_reporter(h)
    out = run(r.send_incident_payload("1000000000000000001", embeds=[{"description": "x"}]))
    assert out.ok is False and out.status_code == 429 and len(posts) == 1
    assert max(v for v in (m.valid_retry_after(x) for x in out.retry_after) if v is not None) == want


def test_b10_risk1_a_global_discord_429_blocks_every_discord_route(tmp_path):
    def h(req):
        return httpx.Response(429, json={"retry_after": 120, "global": True})
    clock = _Clock()
    rep = _discord_reporter(h)
    rep.channels = {"risk": "1000000000000000001", "announcements": "1000000000000000002"}
    svc = _svc2(tmp_path, rep, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    run(svc.incidents.drain())
    inc = svc.incidents
    assert inc._sinks_state["discord-global"].rate_at - clock().timestamp() == pytest.approx(120.0)
    assert not inc._eligible("discord:announcements") and inc._eligible("telegram")


def test_b10_risk1_the_real_telegram_reporter_reads_parameters_and_stops_at_the_429():
    m = _inc_mod()
    posts = []

    def h(req):
        posts.append(req)
        return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 600}},
                              headers={"Retry-After": "30"})
    r = _telegram_reporter(h)
    out = run(r.send_incident_message("<b>x</b>\n" + "word " * 2000))      # several chunks
    assert out.ok is False and out.status_code == 429 and len(posts) == 1   # never more into a 429
    assert max(v for v in (m.valid_retry_after(x) for x in out.retry_after) if v is not None) == 600.0


def test_b10_risk1_two_pages_on_one_route_after_a_600_s_429_wait_for_the_route(tmp_path):
    clock = _Clock()
    at = []

    def h(req):
        at.append(clock().timestamp())
        return httpx.Response(429, json={}, headers={"Retry-After": "600"})
    rep = _discord_reporter(h)
    svc = _svc2(tmp_path, rep, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "first", key=_FKEY)
    svc.alert("critical", _FTITLE, "second", key="probe-stop:sa-probe-000000000002")
    for _ in range(119):
        run(svc.incidents.drain())
        clock.advance(5)
    assert len(at) == 1, at                                      # 595 s: nothing more on that route
    clock.advance(10)
    run(svc.incidents.drain())
    assert len(at) == 2 and at[1] - at[0] >= 600


def test_b10_risk2_telegram_retries_on_its_own_backoff_during_a_long_discord_wait(tmp_path):
    m = _inc_mod()
    clock = _Clock()
    d = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="rate_limited")
    tg_at = []

    class _T(_Tg):
        async def send_message(self, html):
            tg_at.append(clock().timestamp())
            return await super().send_message(html)
    tg = _T([False, True])
    svc = _svc2(tmp_path, d, tg, clock)
    t0 = clock().timestamp()
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    for _ in range(10):
        run(svc.incidents.drain())
        clock.advance(2)
    assert len(tg_at) == 2 and tg_at[1] - t0 == pytest.approx(m.BACKOFF_BASE_S, abs=2.0), tg_at
    assert svc.incidents.items[0].telegram_done is True and len(d.calls) == 1


def test_b10_risk4_a_cancellation_resistant_late_true_is_never_an_ack(tmp_path, monkeypatch):
    m = _inc_mod()
    monkeypatch.setitem(m.SLICES, "discord", 0.05)
    clock = _Clock()

    class _Resist(_Sink):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            from stock_agent.discord_alerts import SendOutcome
            self.calls.append(embeds[0]["description"])
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.17:
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass                                      # resists cancellation
            return SendOutcome(ok=True)
    sink = _Resist([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)

    async def go():
        await svc.incidents.drain(budget=0.05 + m.CLEANUP_RESERVE_S)
        st = svc.incidents._sinks_state["discord:risk"]
        quarantined = st.child is not None and not st.child.done()
        clock.advance(100)
        await svc.incidents.drain()                           # no overlapping send while quarantined
        calls_during = len(sink.calls)
        await asyncio.sleep(0.3)
        return quarantined, calls_during
    quarantined, calls_during = run(go())
    assert quarantined and calls_during == 1
    (it,) = svc.incidents.items
    assert it.discord_done is False and not svc.incidents._acked           # the late True discarded


def test_b10_risk4_stop_is_bounded_with_an_indefinitely_resistant_child(tmp_path):
    m = _inc_mod()
    clock = _Clock()

    class _Forever(_Sink):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            self.calls.append(embeds[0]["description"])
            while True:
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass
    sink = _Forever([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    took = {}

    async def go():
        svc.start_incident_delivery()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if sink.calls:
                break
        t0 = time.monotonic()
        await svc.stop_incident_delivery()
        took["dt"] = time.monotonic() - t0
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(go())
    finally:
        for t in asyncio.all_tasks(loop):
            t.cancel()
        loop.close()
    assert took["dt"] <= m.STOP_BOUND_S + 0.5, took        # B11 R-G3: no store lock wait any more
    assert _ids(tmp_path) == [svc.incidents.items[0].event.event_id]       # persisted before returning


def test_b10_risk4_a_raising_formatter_sends_the_fixed_fallback_and_never_starves_the_next_page(tmp_path):
    m = _inc_mod()
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    real = svc._build_discord_embeds

    def boom(ev, now):
        if ev.body == "bad page":
            raise ValueError("synthetic formatter failure")
        return real(ev, now)
    svc._build_discord_embeds = boom
    svc.alert("critical", _FTITLE, "bad page", key=_FKEY)
    svc.alert("critical", _FTITLE, "next page", key="probe-stop:sa-probe-000000000002")
    run(svc.incidents.drain())
    clock.advance(16)
    run(svc.incidents.drain())
    assert m.FALLBACK_TEXT in sink.calls and "next page" in sink.calls and svc.incidents.items == []


def test_b10_an_always_failing_first_page_never_starves_the_next_page_on_its_route(tmp_path):
    clock = _Clock()
    sink = _Flaky("poison page")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "poison page", key=_FKEY)
    svc.alert("critical", _FTITLE, "healthy page", key="probe-stop:sa-probe-000000000002")
    for _ in range(4):
        run(svc.incidents.drain())
        clock.advance(901)
    assert any(c.startswith("healthy page") for c in sink.calls)
    assert [it.event.body for it in svc.incidents.items] == ["poison page"]


# ================================================================ M4 / Risk 3: identity and episodes

def test_b10_risk3_changed_typed_evidence_after_a_restart_reaches_every_sink(tmp_path):
    clock = _Clock()
    d, tg = _Sink([True]), _Tg([False])
    svc = _svc2(tmp_path, d, tg, clock)
    assert svc.alert("critical", _FTITLE, "same body", key=_FKEY, incident={"gen": 1, "mark": "A"})
    _persist(svc)
    run(svc.incidents.drain())                                   # Discord exactly True, Telegram False
    d2, tg2 = _Sink([True]), _Tg([True])
    again = _svc2(tmp_path, d2, tg2, clock)
    r = again.alert("critical", _FTITLE, "same body", key=_FKEY, incident={"gen": 2, "mark": "B"})
    assert r                                                     # never coalesced into the old row
    for _ in range(3):                                           # the pass budget may split the sends
        run(again.incidents.drain())
    assert d2.calls == ["same body"] and len(tg2.calls) == 2      # B reaches Discord; A still owed
    assert again.incidents.items == []


def test_b10_risk3_the_same_typed_evidence_on_another_route_is_a_new_page(tmp_path):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY, incident={"gen": 1})
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY, incident={"gen": 1}) is m.Admission.SUPPRESSED
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY, incident={"gen": 1}, channel_key="announcements")


def test_b10_m4_the_reminder_inventory_is_pinned():
    m = _inc_mod()
    assert m.REMINDER_KEYS == frozenset({"ibkr-post-probe-held", "ibkr-probe-monitor-down", "ibkr-probe-monitor",
                                         "ibkr-probe-recheck", "probe-stop:state"})
    assert m.in_reminder_inventory("probe-stop:sa-probe-000000000001", None) is True
    assert m.in_reminder_inventory("probe-stop:sa-probe-000000000001", "0" * 64) is False
    for k in ("ibkr:all-writes-held", "ibkr:all-writes-durable", "ibkr:post-probe-held", "ibkr:write-interlock"):
        assert m.in_reminder_inventory(k, None) is False


def test_b10_m4d_an_identity_state_change_breaks_the_episode(tmp_path):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "untyped", key=_FKEY)
    assert svc.alert("critical", _FTITLE, "untyped", key=_FKEY) is m.Admission.SUPPRESSED
    assert svc.alert("critical", _FTITLE, "untyped", key=_FKEY, incident={"gen": 1})     # typed: new
    assert _FKEY not in svc.incidents._episodes
    assert svc.alert("critical", _FTITLE, "untyped", key=_FKEY)                            # new episode


def test_b10_m4c_a_reset_ends_the_episode_and_a_failed_reset_pages_in_full(tmp_path):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    k = "ibkr-probe-monitor"
    assert svc.alert("critical", "IBKR probe monitor", "fixed", key=k)
    assert svc.alert("critical", "IBKR probe monitor", "fixed", key=k) is m.Admission.SUPPRESSED
    svc.incidents.reset_episode(k)
    svc.incidents.items = []
    assert svc.alert("critical", "IBKR probe monitor", "fixed", key=k)
    svc.incidents.items = []
    svc.incidents.reset_failed(k)
    assert m.DEGRADED_RESET in svc.incidents.causes
    assert svc.alert("critical", "IBKR probe monitor", "fixed", key=k)


def _probe_world(tmp_path, monkeypatch):
    """The real engine probe recheck with a fake ledger; the alert sink is the real Scheduler
    ``_alert`` over a real AlertService."""
    from stock_agent.execution import ExecutionEngine
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    s = _sched(svc)
    eng = ExecutionEngine.__new__(ExecutionEngine)
    eng._alert_fn = s._alert
    resets = []
    real = svc.incidents.reset_episode
    svc.incidents.reset_episode = lambda key: (resets.append(key), real(key))[1]
    return eng, svc, resets


@pytest.mark.parametrize("pending,want", [([], ["probe-stop:state"]), ([None], [])])
def test_b10_m4e_recheck_resets_the_state_episode_only_on_a_readable_ledger(tmp_path, monkeypatch, pending, want):
    eng, svc, resets = _probe_world(tmp_path, monkeypatch)
    eng.unproven_probes = lambda: list(pending)
    eng.filled_probes = lambda: list(pending)
    eng._freeze_probe = lambda *a: None

    async def alert(*a, **k):
        return False
    eng.alert = alert
    run(eng.recheck_probe_stops())
    assert resets == want


@pytest.mark.parametrize("persist_ok", [True, False])
def test_b10_m4e_the_ref_episode_resets_only_after_the_strict_proof_persisted(tmp_path, monkeypatch, persist_ok):
    eng, svc, resets = _probe_world(tmp_path, monkeypatch)

    async def verify(symbol, stop):
        return None

    eng.broker = types.SimpleNamespace(verify_probe_stop=verify)
    eng.ledger = types.SimpleNamespace(open_position_meta=lambda s: types.SimpleNamespace(stop_price=1.0))
    eng._coverage_epoch = lambda: 1
    eng._probe_mark = lambda: 7
    eng.now = lambda: __import__("datetime").datetime(2026, 12, 4, tzinfo=__import__("datetime").timezone.utc)

    def kv_set(k, v):
        if not persist_ok:
            raise OSError("synthetic")
    eng._kv_set = kv_set
    eng._hold_all_writes = lambda *a: None
    eng._freeze_probe = lambda *a: None
    eng._paged_incidents = lambda: {}
    eng._probe_buy_verified = lambda r: False
    eng._probe_stop_observed = lambda r: None
    eng._durable_observation = lambda: None
    eng._same_incident = lambda *a, **k: True
    ok = run(eng._verify_probe_stop("SPYX", "sa-probe-000000000001"))
    assert ok is persist_ok
    assert resets == (["probe-stop:sa-probe-000000000001"] if persist_ok else [])


def test_b10_m4c_a_raising_reset_never_raises_into_the_engine(tmp_path, monkeypatch):
    m = _inc_mod()
    eng, svc, _ = _probe_world(tmp_path, monkeypatch)

    def boom(key):
        raise RuntimeError("synthetic")
    svc.incidents._episodes["probe-stop:state"] = object()       # an open episode
    svc.incidents.reset_episode = boom
    eng._incident_episode_reset("probe-stop:state")
    # B12 (one record table): the broken reset ends the episode itself (the next raise pages in full)
    assert "probe-stop:state" not in svc.incidents._episodes and m.DEGRADED_RESET in svc.incidents.causes


# ================================================================ N4 / P5 / S-B9-3 / Risk 6: partition

def test_b10_s3_a_family_page_with_extras_never_enters_the_ordinary_outbox_and_is_page_safe(tmp_path):
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    r = svc.alert("critical", "Hold", "cash $900.50 orderId 4321", key=_FKEY, mirror_telegram=True,
                  fields=[("a", "b", False)])
    assert r and not [it for it in svc.outbox if it.event.key == _FKEY] and _FKEY not in svc.active_keys
    assert all(it.event.key.startswith(_inc_mod().DEGRADED_NOTICE_KEY) for it in svc.outbox)   # notices only
    (it,) = svc.incidents.items
    assert "900.50" not in it.event.body and "4321" not in it.event.body
    assert it.telegram_mirror is True                            # routing control honoured exactly


def test_b10_s3_resolved_on_a_family_key_is_refused_and_leaves_the_incident_untouched(tmp_path, caplog):
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "pending page", key=_FKEY)
    with caplog.at_level("ERROR"):
        assert svc.alert("info", "Resolved", "fine", key=_FKEY, resolved=True) is False
    assert [it.event.body for it in svc.incidents.items] == ["pending page"] and svc.outbox == []
    assert any("resolved=True refused" in r.getMessage() for r in caplog.records)


def test_b10_risk6_a_family_page_with_fields_never_evicts_an_ordinary_critical(tmp_path):
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    svc.config.ALERT_OUTBOX_MAX_ITEMS = 1
    svc.alert("critical", "Ordinary critical", "ordinary", key="ord-crit")
    assert svc.alert("critical", _FTITLE, "family", key=_FKEY, fields=[("a", "b", False)])
    assert [it.event.body for it in svc.outbox] == ["ordinary"]


def test_b10_m8_alert_and_flush_without_a_drain_task_runs_one_scoped_pass(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    assert run(svc.alert_and_flush("critical", _FTITLE, "one-shot page", key=_FKEY))
    assert sink.calls == ["one-shot page"] and svc.incidents.items == []


def test_b10_risk6_a_stopped_loop_never_reports_an_installed_page_as_durable(tmp_path):
    m = _inc_mod()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    loop = asyncio.new_event_loop()
    try:
        async def attach():
            svc.start_incident_delivery()
        loop.run_until_complete(attach())                       # started, then the loop stopped (not closed)
        out = []
        th = threading.Thread(target=lambda: out.append(svc.alert("critical", "IBKR: every write held", "w",
                                                                  key="ibkr:all-writes-held")))
        th.start()
        th.join()
        assert out == [m.Admission.QUEUED_NOT_DURABLE] and out[0].durable is False
        assert svc.incidents.state()["pending"] == 1
        # B12 lead R-N2: the worker sets no cause (that logs); the owner thread's ingest does
        svc.incidents._ingest()
        assert m.DEGRADED_NOT_RUNNING in svc.incidents.causes
        assert [it.durable for it in svc.incidents.items] == [False]
        loop.run_until_complete(svc.stop_incident_delivery())
    finally:
        loop.close()
    assert [d["body"] for d in _store(tmp_path)["items"]] == ["w"]


# ================================================================ N7 / P3 / S-B9-5: cause set

def test_b10_s5_rate_stays_active_while_full_clears(tmp_path):
    m = _inc_mod()
    clock = _Clock()
    d = _Out(ok=False, status_code=429, retry_after_sec=3600.0, error="rate_limited")
    svc = _svc2(tmp_path, d, _NoTg(), clock)
    svc.incidents.cap = 2
    svc.alert("critical", _FTITLE, "rate limited", key=_FKEY)
    run(svc.incidents.drain())
    svc.alert("critical", _FTITLE, "second", key="probe-stop:sa-probe-000000000002")
    assert not svc.alert("critical", _FTITLE, "third", key="probe-stop:sa-probe-000000000003")
    assert {m.DEGRADED_RATE, m.DEGRADED_FULL} <= svc.incidents.causes
    svc.incidents.items = svc.incidents.items[:1]
    run(svc.incidents.drain())
    assert m.DEGRADED_FULL not in svc.incidents.causes and m.DEGRADED_RATE in svc.incidents.causes


def test_b10_p3_the_cause_priority_is_pinned():
    m = _inc_mod()
    assert m.CAUSE_ORDER == (m.DEGRADED_NOT_OWNER, m.DEGRADED_STOPPED, m.DEGRADED_STORE, m.DEGRADED_ROUTE,
                             m.DEGRADED_WRITE,
                             m.DEGRADED_NOT_RUNNING, m.DEGRADED_NO_SINK, m.DEGRADED_FULL, m.DEGRADED_REFUSED,
                             m.DEGRADED_UNSUPPORTED, m.DEGRADED_RESET, m.DEGRADED_RATE)


def test_b10_store_cause_is_sticky_and_a_rejected_store_keeps_early_pages(tmp_path):
    m = _inc_mod()
    p = tmp_path / "alert_incidents.json"
    p.write_text("{not json")
    os.chmod(p, 0o600)
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    th = threading.Thread(target=lambda: svc.alert("critical", "IBKR: every write held", "early",
                                                   key="ibkr:all-writes-held"))
    th.start()
    th.join()                                          # a worker hand-over after the claim's load
    assert svc.incidents.items == [] and svc.incidents.load_refused is True   # B12: loaded at the claim
    svc.incidents._ingest()                            # the owner thread admits it
    assert [it.event.body for it in svc.incidents.items] == ["early"]
    assert m.DEGRADED_STORE in svc.incidents.causes
    run(svc.incidents.drain())
    assert m.DEGRADED_STORE in svc.incidents.causes                 # sticky for the process
    assert (tmp_path / "alert_incidents.json.rejected").exists()


# ================================================================ P1 canonical destination

def test_b10_p1_two_channel_keys_on_one_destination_share_one_floor(tmp_path):
    clock = _Clock()
    sink = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="rate_limited")
    sink.channels = {"risk": "1", "zz-alias": "1", "announcements": "2"}
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "a", key=_FKEY, channel_key="zz-alias")
    svc.alert("critical", _FTITLE, "b", key="probe-stop:sa-probe-000000000002", channel_key="risk")
    run(svc.incidents.drain())
    # B12 lead R-N1 item 4 / R-N4: no alias remap; the state is keyed by the configured NAME and
    # ANY Discord floor gates ALL Discord routes, so the second alias is never sent either
    assert len(sink.calls) == 1 and set(svc.incidents._sinks_state) == {"discord:zz-alias"}
    assert [it.event.body for it in svc.incidents.items] == ["a", "b"]
    _persist(svc)
    assert set(_store(tmp_path)["sinks"]) == {"discord:zz-alias"}


# ================================================================ N6 / S-B9-4b: the operator CLI

def test_b10_s4b_the_operator_runs_a_bounded_incident_pass_and_counts_incidents(tmp_path, monkeypatch):
    """B11 (lead R-G3 / R-G4, risk T1): only a CONNECTING verb (agent.lock held, the incident
    owner) runs the bounded pass and then seals; the offline-verb variant is pinned below."""
    from stock_agent import ibkr_operator as op
    clock = _Clock()
    sink = _Sink([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)

    async def act(client, args, by, account, say):
        say("critical", "IBKR: write interlock", "interlock page", "ibkr:write-interlock")
        return 3, {"refused": True}
    monkeypatch.setattr(op, "_act", act)
    args = types.SimpleNamespace(action=sorted(op.CONNECTING)[0])
    box = {}

    def say(level, title, text, key=None, **kw):
        svc.alert(level, title, text, key=key, **kw)
    async def aclose():
        return None
    code, _ = run(op._run(types.SimpleNamespace(aclose=aclose), args, "tester", "DU0000001", say, svc, box))
    assert code == 3 and sink.calls == ["interlock page"]             # the pass ran (a refusal too)
    assert box["alerts_pending"] == len(svc.outbox) + 1                # the incident is counted
    assert box["incident_delivery"]["sealed"] is True and box["incident_delivery"]["final_save"] is True
    assert [d["body"] for d in _store(tmp_path)["items"]] == ["interlock page"]


def test_b10_s4b_an_offline_verb_runs_no_incident_pass(tmp_path, monkeypatch):
    """B11 (lead R-G3: the operator shared drain is deleted): an offline verb never drains."""
    from stock_agent import ibkr_operator as op
    sink = _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())

    async def act(client, args, by, account, say):
        return 0, {"ok": True}
    monkeypatch.setattr(op, "_act", act)
    svc.alert("critical", "IBKR: write interlock", "interlock page", key="ibkr:write-interlock")
    box = {}
    code, _ = run(op._run(types.SimpleNamespace(), types.SimpleNamespace(action=sorted(op.OFFLINE)[0]), "tester",
                          "DU0000001", lambda *a, **k: None, svc, box))
    assert code == 0 and sink.calls == [] and box["incident_delivery"]["owner"] is False
    assert not svc.incidents.sealed


# ================================================================ M4c: the three scheduler reset sites

def _monitor_fake(svc, gen, recheck_raises=False):
    from types import SimpleNamespace

    from stock_agent.scheduler import StockAgentScheduler

    async def recheck(refresh=False):
        if recheck_raises:
            raise RuntimeError("synthetic")

    async def alert(*a, **k):
        return None
    fake = SimpleNamespace(alerts=svc, _shutdown=False, _probe_monitor_generation=None, _probe_monitor_at=None,
                           _probe_monitor_mark=None, PROBE_MONITOR_REFRESH_S=60.0,
                           engine=SimpleNamespace(recheck_probe_stops=recheck, invalidate_probe_proofs=lambda w: 1),
                           _alert=alert)
    fake.broker = SimpleNamespace(post_probe_hold_reason=None, probe_event_mark=lambda: 0)
    fake._probe_monitor_invalidate = lambda why: StockAgentScheduler._probe_monitor_invalidate(fake, why)
    fake._session_broker = lambda: True
    fake._broker_read_generation = lambda: gen
    return fake


@pytest.mark.parametrize("gen,raises,want", [(None, False, []),
                                             (7, False, ["ibkr-probe-monitor-down", "ibkr-probe-monitor"]),
                                             (7, True, ["ibkr-probe-monitor-down"])])
def test_b10_m4c_the_monitor_resets_only_on_an_observed_clear(tmp_path, gen, raises, want):
    from stock_agent.scheduler import StockAgentScheduler
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    resets = []
    svc.incidents.reset_episode = resets.append
    run(StockAgentScheduler._monitor_probe_stops(_monitor_fake(svc, gen, raises)))
    assert resets == want


@pytest.mark.parametrize("raises,want", [(False, ["ibkr-probe-recheck"]), (True, [])])
def test_b10_m4c_the_execution_cycle_resets_the_recheck_episode_only_when_it_completed(tmp_path, raises, want):
    from types import SimpleNamespace

    from stock_agent.scheduler import StockAgentScheduler
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    resets = []
    svc.incidents.reset_episode = resets.append

    class _Stop(Exception):
        pass

    async def recheck(refresh=False):
        if raises:
            raise RuntimeError("synthetic")

    async def noop(*a, **k):
        return None

    async def stop(*a, **k):
        raise _Stop

    fake = SimpleNamespace(alerts=svc, _engine_resumed=True, _shutdown=False, _verify_session_protection=noop,
                           engine=SimpleNamespace(recheck_probe_stops=recheck), _alert=noop, _maybe_send_probe=stop)
    with pytest.raises(_Stop):
        run(StockAgentScheduler._run_execution_cycle(fake))
    assert resets == want


def test_b10_m4c_a_raising_scheduler_reset_force_breaks_and_never_raises(tmp_path):
    m = _inc_mod()
    from stock_agent.scheduler import _incident_episode_reset
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())

    def boom(key):
        raise RuntimeError("synthetic")
    svc.incidents._episodes["ibkr-probe-monitor"] = object()     # an open episode
    svc.incidents.reset_episode = boom
    _incident_episode_reset(svc, "ibkr-probe-monitor")
    _incident_episode_reset(object(), "ibkr-probe-monitor")          # not an AlertService: no-op
    # B12 (one record table): the broken reset ends the episode itself (the next raise pages in full)
    assert "ibkr-probe-monitor" not in svc.incidents._episodes and m.DEGRADED_RESET in svc.incidents.causes
