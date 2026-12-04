"""B15 (Risk BLOCK on B14 d805b2b; lead R-N7). Synthetic data only."""

from __future__ import annotations

import pytest

from tests.test_ibkr_probe_lifecycle import run

_RKEY, _RTITLE = "ibkr-post-probe-held", "IBKR: writes held after the probe"   # a reminder-inventory key
_TKEY, _TTITLE = "ibkr:write-interlock", "IBKR: write interlock"              # a typed, non-inventory key


def _m():
    import stock_agent.incident_delivery as m
    return m


def _first(tmp_path, key, title, incident=None):
    """Process 1 at ALERT_ROUTE_EPOCH 0: one page admitted, never delivered, sealed to disk."""
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    kw = {} if incident is None else {"incident": incident}
    assert svc.alert("critical", title, "same page", key=key, **kw)
    run(svc.incidents.drain())
    run(svc.incidents.stop())
    return svc


def _second(tmp_path, epoch=1):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc_unclaimed
    sink = _Sink([True])
    svc = _svc_unclaimed(tmp_path, sink, _NoTg(), _Clock())
    svc.config.ALERT_ROUTE_EPOCH = epoch
    svc.claim_incident_owner()
    return svc, sink


# ================================================================ item 2: the stamp is part of admission equivalence

def test_b15_2_a_held_reminder_never_absorbs_an_identical_raise_after_a_restart(tmp_path):
    m = _m()
    _first(tmp_path, _RKEY, _RTITLE)
    svc, sink = _second(tmp_path)
    inc = svc.incidents
    [old] = inc.items
    old_stamp = old.stamp
    assert old.held is True and old.stamp[1] == 0 and m.DEGRADED_ROUTE in inc.causes
    svc.alert("critical", _RTITLE, "same page", key=_RKEY)       # identical raise at epoch 1
    assert len(inc.items) == 2 and inc.items[0] is old
    new = inc.items[1]
    assert new.held is False and new.stamp == inc._claim_stamp and new.stamp[1] == 1
    run(inc.drain())
    assert sum("same page" in c for c in sink.calls) == 1          # the NEW item was sent
    assert inc.items == [old] and old.held is True and old.stamp == old_stamp   # old: held, not re-stamped
    assert old.discord_done is not True
    svc.alert("critical", _RTITLE, "same page", key=_RKEY)       # its own epoch-1 episode now absorbs it
    assert inc.items == [old]


def test_b15_2_a_held_typed_page_never_suppresses_its_identical_raise_after_a_restart(tmp_path):
    incident = {"kind": "synthetic", "ref": "0000001"}
    _first(tmp_path, _TKEY, _TTITLE, incident)
    svc, sink = _second(tmp_path)
    inc = svc.incidents
    [old] = inc.items
    assert old.held is True and old.identity is not None
    svc.alert("critical", _TTITLE, "same page", key=_TKEY, incident=incident)
    assert len(inc.items) == 2 and inc.items[0] is old and inc.items[1].held is False
    assert inc.items[1].stamp == inc._claim_stamp and old.stamp[1] == 0
    run(inc.drain())
    assert sum("same page" in c for c in sink.calls) == 1 and inc.items == [old] and old.held is True
    svc.alert("critical", _TTITLE, "same page", key=_TKEY, incident=incident)   # ACKed at epoch 1: suppressed
    assert inc.items == [old]


# ================================================================ item 1 (R-N7): no in-process tripwire

def _late_change(inc, change):
    """``change`` runs AFTER every parent-side check of this send and BEFORE the queued child."""
    orig = inc._construct

    def late(*a):
        coro = orig(*a)
        change()
        return coro
    inc._construct = late
    return orig


@pytest.mark.parametrize("what", ["epoch", "names"])
def test_b15_1_an_in_process_mutation_changes_no_stamp_and_the_restart_holds_both(tmp_path, what):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    m = _m()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    inc = svc.incidents
    claim = inc._claim_stamp
    assert svc.alert("critical", _TTITLE, "before the change", key=_TKEY)
    if what == "epoch":
        svc.config.ALERT_ROUTE_EPOCH = 1
    else:
        svc.discord.channels = {"risk": "1"}                   # an instance attribute: "announcements" gone
    assert inc._stamp_now() != claim
    assert svc.alert("critical", _TTITLE, "after the change", key=_TKEY)
    assert [it.stamp for it in inc.items] == [claim, claim]    # the CLAIM stamp, never a live re-read
    run(inc.stop())
    again = _second(tmp_path)[0] if what == "epoch" else _restart_names(tmp_path)
    assert [it.held for it in again.incidents.items] == [True, True]
    assert m.DEGRADED_ROUTE in again.incidents.causes            # detected at the process start


def _restart_names(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc_unclaimed
    sink = _Sink([True])
    sink.channels = {"risk": "1"}
    svc = _svc_unclaimed(tmp_path, sink, _NoTg(), _Clock())
    svc.claim_incident_owner()
    return svc


def test_b15_1_a_change_after_the_parent_check_has_no_latch_and_is_documented_unverified(tmp_path):
    from stock_agent.ibkr_operator import _incident_problem
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    m = _m()
    d = _Sink([True])
    svc = _svc2(tmp_path, d, _NoTg(), _Clock())
    inc = svc.incidents
    assert svc.alert("critical", _TTITLE, "one page", key=_TKEY)
    _late_change(inc, lambda: setattr(svc.config, "ALERT_ROUTE_EPOCH", 1))
    run(inc.drain())
    assert any("one page" in c for c in d.calls) and inc.items == []   # unsupported: no in-process check
    assert m.DEGRADED_ROUTE not in inc.causes and not hasattr(inc, "_route_changed")
    rep = run(inc.stop())
    assert "route_changed" not in rep
    doc = " ".join(m.__doc__.split())
    assert "detected at process start only" in doc and "unsupported and UNVERIFIED" in doc
    assert "routes of the next process start" in doc
    assert "detected at process start only" in _incident_problem({"held": 1, "owner": True, "final_save": True,
                                                                   "abandoned": False})


def test_b15_1_the_marker_failure_log_claims_no_send(tmp_path, monkeypatch, caplog):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    inc = svc.incidents
    assert svc.alert("critical", _TTITLE, "one page", key=_TKEY)
    monkeypatch.setattr(inc, "_save", lambda: False)
    with caplog.at_level("ERROR"):
        run(inc.drain())
    msgs = [r.getMessage() for r in caplog.records if "not recorded durably" in r.getMessage()]
    assert msgs and not any("sent" in x for x in msgs)


# ================================================================ Security S1 / S2: an UNREADABLE claim stamp

def _unreadable(monkeypatch):
    m = _m()

    def boom(_self):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(m.IncidentDelivery, "_route_names", boom)


def _v3_store(tmp_path):
    import json

    from tests.test_ibkr_b12 import _routed_item, _write
    m = _m()
    d = _routed_item()
    d.pop("route_names")
    d.pop("route_epoch")
    _write(tmp_path, json.dumps({"version": m.STORE_VERSION_B11, "items": [d], "sinks": {}, "notices": []}))


@pytest.mark.parametrize("store", ["v4", "v3"])
def test_b15_s1_routes_raising_at_the_claim_load_hold_refuse_and_send_no_page(tmp_path, monkeypatch, store):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _doc, _NoTg, _Sink, _svc_unclaimed
    from tests.test_ibkr_b12 import _routed_item, _write
    m = _m()
    if store == "v4":
        _write(tmp_path, _doc([_routed_item()]))
    else:
        _v3_store(tmp_path)
    d = _Sink([True])
    svc = _svc_unclaimed(tmp_path, d, _NoTg(), _Clock())
    _unreadable(monkeypatch)
    svc.claim_incident_owner()                                     # S1: returns; the load ran
    inc = svc.incidents
    assert inc._is_owner is True and inc._claim_stamp is None and inc.load_refused is False
    assert [it.held for it in inc.items] == [True]                # S2 (i): two unknowns never match
    assert svc.alert("critical", _FTITLE, "new page", key="ibkr:write-interlock") is m.Admission.REFUSED
    assert len(inc.items) == 1 and m.DEGRADED_REFUSED in inc.causes
    for _ in range(3):
        run(inc.drain())
    assert not any("one page" in c or "new page" in c for c in d.calls)   # no PAGE under an unknown stamp
    rep = run(inc.stop())
    assert rep["final_save"] is True and rep["held"] == 1 and rep["pending"] == 1
    assert rep["refused"] == {m.DEGRADED_REFUSED: 1}                # counted: the seal is unclean
    monkeypatch.undo()
    again = _svc_unclaimed(tmp_path, _Sink([True]), _NoTg(), _Clock())
    again.claim_incident_owner()
    assert [it.held for it in again.incidents.items] == [store == "v3"]   # v4 matches again; v3 stays held


def test_b15_s2_a_v3_unstamped_record_is_saved_unstamped_and_stays_held_on_every_reload(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    from tests.test_ibkr_b10 import _store
    _v3_store(tmp_path)
    for _ in range(2):
        d = _Sink([True])
        svc = _svc2(tmp_path, d, _NoTg(), _Clock())
        assert [it.held for it in svc.incidents.items] == [True] and svc.incidents.load_refused is False
        svc.incidents._dirty = True
        rep = run(svc.incidents.stop())
        assert rep["final_save"] is True and "one page" not in d.calls
        [doc] = _store(tmp_path)["items"]
        assert doc["route_names"] is None and doc["route_epoch"] is None


@pytest.mark.parametrize("names,epoch", [(None, 0), (["discord:risk"], None), ([], None), (None, -1)])
def test_b15_s2_a_mixed_stamp_is_rejected(names, epoch):
    m = _m()
    assert m._stamp_from(None, None) is None
    with pytest.raises(m._Unsafe):
        m._stamp_from(names, epoch)


# ================================================================ Test T1: held pages never drive the wake

@pytest.mark.parametrize("why", ["epoch", "unreadable"])
def test_b15_t1_only_held_pages_pending_never_spin_the_drain(tmp_path, monkeypatch, why):
    import asyncio

    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc_unclaimed
    from tests.test_ibkr_b12 import _routed_item, _write
    m = _m()
    _write(tmp_path, _doc([_routed_item()]))
    d = _Sink([True])
    svc = _svc_unclaimed(tmp_path, d, _NoTg(), _Clock())
    if why == "epoch":
        svc.config.ALERT_ROUTE_EPOCH = 1
    else:
        _unreadable(monkeypatch)
    svc.claim_incident_owner()
    inc = svc.incidents
    assert [it.held for it in inc.items] == [True]
    passes, saves = [0], [0]
    real_drain, real_save = inc.drain, inc._save

    async def drain(**kw):
        passes[0] += 1
        return await real_drain(**kw)

    def save():
        saves[0] += 1
        return real_save()
    inc.drain, inc._save = drain, save

    async def go():
        inc.start()
        await asyncio.sleep(0.3)
        first = (passes[0], saves[0])
        await asyncio.sleep(1.2)
        out = (passes[0], saves[0])
        await inc.stop()
        return first, out
    first, out = run(go())
    assert out[0] <= 2 and out == first                           # no repeated passes, no extra saves
    assert inc._next_wake() == m.IDLE_WAKE_S
    assert not any("one page" in c for c in d.calls)


def test_b15_s2_the_r_n4_overflow_refusal_is_now_counted_and_the_seal_unclean(tmp_path, caplog):
    from stock_agent.ibkr_operator import _incident_problem
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _NoTg, _Sink, _svc2
    m = _m()
    sink = _Sink([True])
    sink.channels = {f"c{i:02d}": str(i + 1) for i in range(m.MAX_SINKS - 1)}
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "page", key="ibkr:write-interlock") is m.Admission.REFUSED
    with caplog.at_level("INFO"):
        rep = run(svc.incidents.stop())
    assert rep["refused"] == {m.DEGRADED_REFUSED: 1} and rep["held"] == 0 and rep["final_save"] is True
    sealed = [r for r in caplog.records if "Incident page delivery sealed" in r.getMessage()]
    assert sealed and sealed[-1].levelname == "ERROR"                # not clean
    assert "1 incident page(s) refused by the incident store rules" in _incident_problem(rep)
