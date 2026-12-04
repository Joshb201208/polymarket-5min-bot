"""B13 (Risk BLOCK on B12 13ea24c, six items). Synthetic data only."""

from __future__ import annotations

import asyncio
import io
import json
import threading

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ledger import IntentStatus
from tests.test_ibkr_b11 import op_env  # noqa: F401 - the operator fixture
from tests.test_ibkr_probe_lifecycle import REF, _book, _setup, run

_BOOT_A = "aaaaaaaa-0000-0000-0000-000000000001"
_BOOT_B = "bbbbbbbb-0000-0000-0000-000000000002"


def _m():
    import stock_agent.incident_delivery as m
    return m


# ================================================================ 1. always-seal on cancellation

def _op_main(env, factory, argv=("--by", "operator", "clear-rollback")):
    out = io.StringIO()
    try:
        env.main(list(argv), factory, out)
        raised = None
    except BaseException as e:  # noqa: BLE001 - the test inspects it
        raised = e
    text = out.getvalue()
    return raised, (json.loads(text) if text.strip() else None)


def _op_setup(tmp_path, env, *, close=None, scoped=None, sink=None):
    from tests.test_ibkr_b7 import _Sink
    from tests.test_ibkr_b11 import _non_owner, _OpAlerts
    sink = sink or _Sink([True])
    svc = _non_owner(tmp_path, sink)
    env.alerts = _OpAlerts(svc)

    def factory(config):
        c = env.factory(config)

        async def act(**_k):
            c.session.alert("critical", "IBKR: write interlock", "interlock page", "ibkr:write-interlock")
            raise RuntimeError("synthetic refusal after the page")
        c.entry_stage_action = act
        if close is not None:
            c.aclose = close
        return c
    if scoped is not None:
        svc.incidents.drain_scoped = scoped
    return svc, sink, factory


def test_b13_r1_a_cancelled_client_close_still_seals_and_reports_then_propagates(tmp_path, op_env):
    async def cancelled_close():
        raise asyncio.CancelledError()
    svc, sink, factory = _op_setup(tmp_path, op_env, close=cancelled_close)
    raised, body = _op_main(op_env, factory)
    assert isinstance(raised, asyncio.CancelledError)              # it still propagates
    assert svc.incidents.sealed and body is not None                # ... AFTER the seal and the report
    assert body["incident_delivery"]["final_save"] is True and sink.calls == ["interlock page"]
    assert body["facts"]["cleanup_failed"] == ["client close"]


def test_b13_r1_a_cancelled_incident_pass_still_seals_and_reports_then_propagates(tmp_path, op_env):
    async def cancelled_pass():
        raise asyncio.CancelledError()
    svc, _sink, factory = _op_setup(tmp_path, op_env, scoped=cancelled_pass)
    raised, body = _op_main(op_env, factory)
    assert isinstance(raised, asyncio.CancelledError)
    assert svc.incidents.sealed and body["incident_delivery"]["final_save"] is True
    assert body["facts"]["cleanup_failed"] == ["incident pass"]


def test_b13_r1_a_raising_recorder_setup_still_seals_and_reports(tmp_path, op_env, monkeypatch):
    from stock_agent import ibkr_operator as op

    def boom(_alerts):
        raise RuntimeError("synthetic recorder failure")
    monkeypatch.setattr(op, "record_raw", boom)
    svc, _sink, factory = _op_setup(tmp_path, op_env)
    raised, body = _op_main(op_env, factory)
    assert raised is None and svc.incidents.sealed
    assert body["incident_delivery"]["final_save"] is True and "facts" in body


def test_b13_r1_a_raising_cleanup_lookup_is_inside_the_guard(tmp_path, op_env):
    from tests.test_ibkr_b11 import _OpAlerts
    svc, _sink, factory = _op_setup(tmp_path, op_env)

    class _Bad(_OpAlerts):
        @property
        def incidents(self):
            raise RuntimeError("synthetic accessor failure")
    op_env.alerts = _Bad(svc)
    raised, body = _op_main(op_env, factory)
    assert raised is None and body is not None
    assert "incident lookup" in body["facts"]["cleanup_failed"]
    assert body["facts"]["durability"] == "unknown" and body["alerts_pending"] is None   # never a number


def test_b13_r1_a_store_rejected_at_load_reports_the_count_as_unknown(tmp_path, op_env):
    from tests.test_ibkr_b12 import _write
    _write(tmp_path, "{broken")
    svc, _sink, factory = _op_setup(tmp_path, op_env)
    raised, body = _op_main(op_env, factory)
    assert raised is None and body["incident_delivery"]["load_refused"] is True
    assert body["alerts_pending"] is None                          # the prose says unknown: so does this
    assert "count unknown" in body["incident_pages"]


# ================================================================ 2. one-save accounting

def _owner(tmp_path, d=None, tg=None):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    return _svc2(tmp_path, d or _Sink([False]), tg or _NoTg(), _Clock())


def test_b13_r2_a_second_stop_while_stopping_returns_the_one_seal_result(tmp_path):
    svc = _owner(tmp_path)
    inc = svc.incidents

    async def go():
        inc.start()
        a = asyncio.ensure_future(inc.stop())
        b = asyncio.ensure_future(inc.stop())
        return await a, await b
    ra, rb = run(go())
    assert ra is rb and ra is inc.stop_report and ra["final_save"] is True
    assert run(inc.stop()) is ra                                   # after the seal too


def test_b13_r2_an_interrupted_stop_with_the_drain_still_running_is_abandoned(tmp_path):
    svc = _owner(tmp_path)
    inc = svc.incidents

    async def stubborn():
        n = 0
        while True:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                n += 1
                if n >= 2:                                         # stop()'s cancel, then the abandon
                    return

    async def go():
        inc.start()
        inc._task.cancel()
        inc._task = asyncio.get_running_loop().create_task(stubborn())
        s = asyncio.ensure_future(inc.stop())
        await asyncio.sleep(0.05)
        s.cancel()                                                 # the caller is interrupted mid-wait
        with pytest.raises(asyncio.CancelledError):
            await s
        await asyncio.sleep(0)
    run(go())
    assert inc.sealed and inc.stop_report["abandoned"] is True


# ================================================================ 3. capacity hand-over loss

def test_b13_r3_a_handed_over_page_refused_at_the_final_ingest_is_counted_and_not_clean(tmp_path, caplog):
    from stock_agent.alerts import Severity
    from stock_agent.ibkr_operator import _incident_problem
    from tests.test_ibkr_b7 import _FTITLE
    m = _m()
    svc = _owner(tmp_path)
    inc = svc.incidents
    inc.cap = 1
    got = []
    t = threading.Thread(target=lambda: got.append(
        inc.enqueue(Severity.CRITICAL, _FTITLE, "worker page", "probe-stop:sa-probe-000000000001", None)))
    t.start()
    t.join()
    assert got == [m.Admission.QUEUED_NOT_DURABLE]                  # the worker was told "queued"
    assert svc.alert("critical", _FTITLE, "owner page", key="probe-stop:sa-probe-000000000002")
    caplog.set_level("INFO", logger="stock_agent.incident_delivery")
    rep = run(inc.stop())
    assert [it.event.body for it in inc.items] == ["owner page"]
    assert rep["refused"] == {m.DEGRADED_FULL: 1}                   # never a silent drop
    assert any("sealed" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)   # not clean
    assert "queue was full" in _incident_problem(rep)


# ================================================================ 4. the stamp at the choke point

def test_b13_r4_an_epoch_bump_and_retarget_after_admission_holds_the_page(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    m = _m()
    d = _Sink([True])
    svc = _owner(tmp_path, d)
    assert svc.alert("critical", _FTITLE, "one page", key=_FKEY)
    [it] = svc.incidents.items
    svc.config.ALERT_ROUTE_EPOCH = 1                               # the operator's bump ...
    d.channels = {**d.channels, "risk": "999"}                     # ... and the retarget
    run(svc.incidents.drain())
    assert "one page" not in d.calls                               # nothing sent
    assert svc.incidents.items == [it] and it.held is True         # pending, unresolved
    assert m.DEGRADED_ROUTE in svc.incidents.causes


def test_b13_r4_an_owed_notice_goes_to_the_current_routes_by_design(tmp_path):
    from tests.test_ibkr_b7 import _Sink
    m = _m()
    d = _Sink([True])
    svc = _owner(tmp_path, d)
    inc = svc.incidents
    inc._cause_on(m.DEGRADED_FULL)
    svc.config.ALERT_ROUTE_EPOCH = 1                               # the freeze covers PAGES only
    run(inc.drain())
    assert m.DEGRADED_FULL_TEXT in d.calls and m.DEGRADED_FULL not in inc._notices
    assert "owed notice is a fixed-text diagnostic" in " ".join(inc._live.__doc__.split())


# ================================================================ 5. fold = merge

def _fold_store(tmp_path, mono0):
    from datetime import datetime, timezone

    from stock_agent.incident_delivery import STORE_VERSION, _iso
    from tests.test_ibkr_b12 import _write
    at = _iso(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))

    def entry(wait, left):
        return {"boot_id": _BOOT_A, "mono_deadline_ns": int(round((mono0 + left) * 1e9)), "wait_s": wait,
                "not_before_at": at}
    _write(tmp_path, json.dumps({"version": STORE_VERSION, "items": [], "notices": [],
                                 "sinks": {"discord:old1": entry(86400.0, 10.0),
                                           "discord:old2": entry(600.0, 600.0)}}))


def _reader(tmp_path, boot, mono0):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc_unclaimed
    s = _svc_unclaimed(tmp_path, _Sink([True]), _NoTg(), _Clock())
    s.incidents._mono = lambda: mono0
    s.incidents._boot = s.incidents._boot_w = boot
    s.claim_incident_owner()
    return s


def test_b13_r5_folded_floors_are_merged_and_the_longer_wait_survives_a_reboot(tmp_path):
    m = _m()
    mono0 = 5000.0
    _fold_store(tmp_path, mono0)
    s = _reader(tmp_path, _BOOT_A, mono0)
    g = s.incidents._sinks_state[m.DISCORD_GLOBAL]
    assert g.rate_at == pytest.approx(mono0 + 600.0)               # the later same-boot deadline
    assert g.rate_entry["wait_s"] == 86400.0                       # AND the longer full wait
    s.incidents._save()
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())["sinks"]
    assert saved[m.DISCORD_GLOBAL]["wait_s"] == 86400.0
    again = _reader(tmp_path, _BOOT_B, 10.0)                       # reboot: the FULL longer wait
    assert again.incidents._sinks_state[m.DISCORD_GLOBAL].rate_at == pytest.approx(10.0 + 86400.0)


def _floored(tmp_path, left):
    """An owner whose Telegram route holds a real 86,400 s floor with ``left`` seconds to go."""
    from tests.test_ibkr_b7 import _Sink
    svc = _owner(tmp_path, _Sink([True]))
    inc = svc.incidents
    t = [1000.0]
    inc._mono = lambda: t[0]
    st = inc._sink("telegram")
    st.rate_entry, st.rate_at = inc._rate_entry(86400.0)
    t[0] += 86400.0 - left
    return inc, st, t


def test_b13_g_a_new_429_on_an_active_floor_keeps_the_longer_full_wait(tmp_path):
    inc, st, t = _floored(tmp_path, 10.0)
    inc._fail(st, 429, "rate_limited", stated=(50,))
    assert st.rate_at == pytest.approx(t[0] + 50.0)              # the later monotonic deadline ...
    assert st.rate_entry["wait_s"] == 86400.0                     # ... AND the largest reboot wait
    inc._dirty = True
    assert inc._save()
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())["sinks"]["telegram"]
    assert saved["wait_s"] == 86400.0                             # persisted 86,400 (never 50)


def test_b13_g_an_expired_floor_is_not_carried_into_a_new_429(tmp_path):
    inc, st, t = _floored(tmp_path, -1.0)                          # expired one second ago
    inc._fail(st, 429, "rate_limited", stated=(50,))
    assert st.rate_at == pytest.approx(t[0] + 50.0)
    assert st.rate_entry["wait_s"] == 50.0                         # not inflated by the old floor


# ================================================================ (d) load prunes only exact persisted ACKs

@pytest.mark.parametrize("done", [True, False])
def test_b13_d_load_prunes_only_a_record_whose_required_sinks_have_persisted_acks(tmp_path, done):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoTg, _Sink, _svc_unclaimed
    m = _m()
    w = _owner(tmp_path, _Sink([False]))
    assert w.alert("critical", _FTITLE, "one page", key=_FKEY)
    [it] = w.incidents.items
    assert it.required[0] is not None and it.required[1] is False   # required: Discord only
    it.discord_done = done
    it.stamp = (("discord:zz_gone",), 7)                         # a route mismatch on reload
    w.incidents._dirty = True
    assert w.incidents._save()
    d = _Sink([True])
    r = _svc_unclaimed(tmp_path, d, _NoTg(), _Clock())
    r.claim_incident_owner()
    inc = r.incidents
    run(inc.drain())
    assert "one page" not in d.calls                               # never a send
    assert inc._acked == {}                                        # never a new ACK
    if done:
        assert inc.items == []                                     # its exact ACK was persisted
    else:
        [kept] = inc.items                                         # an unresolved mismatch is KEPT
        assert kept.held is True and m.DEGRADED_ROUTE in inc.causes


# ================================================================ Test 7: a lost reset is never a lost page

def _off_thread(fn):
    t = threading.Thread(target=fn)
    t.start()
    t.join()


def _full(inc, monkeypatch):
    import queue

    def full(_entry):
        raise queue.Full
    monkeypatch.setattr(inc._q, "put_nowait", full)


def _one_episode(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    m = _m()
    svc = _owner(tmp_path, _Sink([True] * 4))
    assert svc.alert("critical", _FTITLE, "same body", key=_FKEY)
    run(svc.incidents.drain())
    assert svc.alert("critical", _FTITLE, "same body", key=_FKEY) == m.Admission.SUPPRESSED   # the control
    return svc, m


@pytest.mark.parametrize("verb", ["reset_episode", "reset_failed"])
def test_b13_t7_an_off_thread_reset_refused_at_the_hand_over_never_suppresses_the_next_page(
        tmp_path, monkeypatch, verb):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE
    svc, m = _one_episode(tmp_path)
    inc = svc.incidents
    _full(inc, monkeypatch)
    _off_thread(lambda: getattr(inc, verb)(_FKEY))               # REFUSED at the hand-over
    monkeypatch.undo()
    inc._ingest()                                                  # the owner's next ingest
    assert inc._episodes == {} and m.DEGRADED_RESET in inc.causes
    assert svc.alert("critical", _FTITLE, "same body", key=_FKEY)  # ADMITTED (a duplicate, never lost)


def test_b13_t7_a_full_page_hand_over_alone_does_not_clear_the_episodes(tmp_path, monkeypatch):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE
    svc, m = _one_episode(tmp_path)
    inc = svc.incidents
    _full(inc, monkeypatch)
    _off_thread(lambda: svc.alert("critical", "SPYX: IBKR probe filled, stop not verified", "other body",
                                  key="probe-stop:sa-probe-000000000002"))   # a page meets FULL
    monkeypatch.undo()
    inc._ingest()
    assert _FKEY in inc._episodes and m.DEGRADED_FULL in inc.causes and m.DEGRADED_RESET not in inc.causes
    assert svc.alert("critical", _FTITLE, "same body", key=_FKEY) == m.Admission.SUPPRESSED


# ================================================================ 6. R-H: an accepted order is never downgraded

def test_b13_r6_an_accepted_probe_is_persisted_submitted_with_its_broker_id(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    ids = []
    real_submit = eng.broker.submit_order

    async def submit(req):
        o = await real_submit(req)
        ids.append(str(o.id))
        return o
    monkeypatch.setattr(eng.broker, "submit_order", submit)
    real_ack = eng.ledger.ack_intent
    flaky = {"n": 0}

    def ack(iid, status, **k):
        if status == IntentStatus.SUBMITTED and flaky["n"] == 0:
            flaky["n"] += 1
            raise RuntimeError("synthetic transient ledger failure")    # _mark_accepted swallows it
        return real_ack(iid, status, **k)
    monkeypatch.setattr(eng.ledger, "ack_intent", ack)

    async def wait_lost(*a, **k):
        raise BrokerError("server", "poll lost (test)", uncertain=True)
    monkeypatch.setattr(eng.broker, "wait_terminal", wait_lost)
    run(eng.run_ibkr_probe(_book))
    it = eng.ledger.intent_by_client_order_id(REF)
    assert ids and it.status == IntentStatus.SUBMITTED and it.broker_order_id == ids[0]
    assert len(calls["held"]) == 1 and "after it was accepted" in calls["held"][0]
