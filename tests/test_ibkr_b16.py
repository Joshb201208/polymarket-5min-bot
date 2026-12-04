"""B16 (Risk BLOCK on B15 bbfe809; lead R-N8). Synthetic data only."""

from __future__ import annotations

import threading

import pytest

from tests.test_ibkr_probe_lifecycle import run

_TKEY, _TTITLE = "ibkr:write-interlock", "IBKR: write interlock"


def _m():
    import stock_agent.incident_delivery as m
    return m


class _Unreadable:
    """A REAL raising accessor: the Discord reporter's token property raises (no stub of the
    delivery's own helpers)."""
    channels = {"risk": "1", "announcements": "2"}

    def __init__(self):
        self.calls = []

    @property
    def token(self):
        raise RuntimeError("synthetic unreadable token")

    def options_channel(self, _k):
        return ""


def _store_page(tmp_path, **over):
    from tests.test_ibkr_b7 import _doc
    from tests.test_ibkr_b12 import _routed_item, _write
    return _write(tmp_path, _doc([_routed_item(**over)]))


def _unclaimed(tmp_path, sink):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _svc_unclaimed
    return _svc_unclaimed(tmp_path, sink, _NoTg(), _Clock())


def _bad_epoch_config(svc):
    cls = type(svc.config)

    def boom(_self):
        raise RuntimeError("synthetic unreadable epoch")
    svc.config.__class__ = type("_RaisingConfig", (cls,), {"ALERT_ROUTE_EPOCH": property(boom)})


# ================================================================ Risk 1 / R-N8: an unreadable claim never strands or erases

@pytest.mark.parametrize("accessor", ["token", "epoch"])
def test_b16_r1_a_raising_accessor_at_the_claim_holds_the_page_and_keeps_it_on_disk(tmp_path, accessor):
    from tests.test_ibkr_b7 import _Sink
    m = _m()
    _store_page(tmp_path)
    sink = _Unreadable() if accessor == "token" else _Sink([True])
    svc = _unclaimed(tmp_path, sink)
    if accessor == "epoch":
        _bad_epoch_config(svc)
    svc.claim_incident_owner()                                     # returns; the load ran
    inc = svc.incidents
    assert inc._is_owner and inc._loaded and inc._claim_stamp is None and inc.load_refused is False
    assert [it.held for it in inc.items] == [True]
    assert m.DEGRADED_REFUSED in inc.causes and m.DEGRADED_ROUTE in inc.causes
    assert svc.alert("critical", _TTITLE, "new page", key=_TKEY) is m.Admission.REFUSED
    for _ in range(2):
        run(inc.drain())
    assert not any("one page" in c or "new page" in c for c in sink.calls)        # no PAGE was sent
    rep = run(inc.stop())
    assert rep["final_save"] is True and rep["pending"] == 1 and rep["refused"] == {m.DEGRADED_REFUSED: 1}
    good = _Sink([True])
    again = _unclaimed(tmp_path, good)                             # the next start: readable
    again.claim_incident_owner()
    [it] = again.incidents.items
    assert it.held is False and it.event.body == "one page"        # still on disk, never erased
    run(again.incidents.drain())
    assert "one page" in good.calls


def test_b16_r1_an_unbuildable_notice_is_owed_by_cause_and_built_at_a_readable_start(tmp_path):
    from stock_agent.alerts import Severity
    from tests.test_ibkr_b7 import _Sink
    from tests.test_ibkr_b10 import _store
    m = _m()
    svc = _unclaimed(tmp_path, _Unreadable())
    svc.claim_incident_owner()
    inc = svc.incidents
    # lead R-N11 (B17): an unreadable route is NOT an empty one: NO notice item is built (never a
    # guess, never required=None); the notice stays owed BY CAUSE NAME
    assert m.DEGRADED_REFUSED not in inc._notices and m.DEGRADED_REFUSED in inc._owed
    with pytest.raises(RuntimeError):
        inc._routes(Severity.CRITICAL, "risk")
    run(inc.drain())
    assert m.DEGRADED_REFUSED in inc._owed                         # still owed, never retired
    run(inc.stop())
    assert m.DEGRADED_REFUSED in _store(tmp_path)["notices"]
    good = _Sink([True])
    again = _unclaimed(tmp_path, good)
    again.claim_incident_owner()
    run(again.incidents.drain())
    assert m.DEGRADED_REFUSED_TEXT in good.calls


def test_b16_r1_an_aborted_load_never_writes_the_store(tmp_path, monkeypatch):
    from tests.test_ibkr_b7 import _Sink
    m = _m()
    path = _store_page(tmp_path)
    before = path.read_bytes()
    svc = _unclaimed(tmp_path, _Sink([True]))

    def boom(_self, _now):                                         # B17 R-N10: _load takes the claim's instant
        raise RuntimeError("synthetic load failure")
    monkeypatch.setattr(m.IncidentDelivery, "_load", boom)
    with pytest.raises(RuntimeError):
        svc.claim_incident_owner()
    inc = svc.incidents
    assert inc._is_owner and not inc._loaded
    svc.alert("critical", _TTITLE, "new page", key=_TKEY)
    assert inc._save() is False
    rep = run(inc.stop())
    assert rep["final_save"] is False and path.read_bytes() == before   # the pending page never erased


@pytest.mark.parametrize("epoch", [-1, -5, 10 ** 9, "1", 1.0, True])
def test_b16_r1_an_invalid_epoch_at_the_claim_is_unknown(tmp_path, epoch):
    from tests.test_ibkr_b7 import _Sink
    m = _m()
    _store_page(tmp_path)
    svc = _unclaimed(tmp_path, _Sink([True]))
    svc.config.ALERT_ROUTE_EPOCH = epoch
    svc.claim_incident_owner()
    inc = svc.incidents
    assert inc._claim_stamp is None and [it.held for it in inc.items] == [True]
    assert svc.alert("critical", _TTITLE, "new page", key=_TKEY) is m.Admission.REFUSED
    assert {k: v for k, v in inc.refused.items() if v} == {m.DEGRADED_REFUSED: 1}


@pytest.mark.parametrize("live", [0, -1])
def test_b16_r1_a_stored_epoch_minus_one_never_matches(tmp_path, live):
    from tests.test_ibkr_b7 import _Sink
    _store_page(tmp_path, route_epoch=-1)
    sink = _Sink([True])
    svc = _unclaimed(tmp_path, sink)
    svc.config.ALERT_ROUTE_EPOCH = live
    svc.claim_incident_owner()
    assert [it.held for it in svc.incidents.items] == [True]
    run(svc.incidents.drain())
    assert "one page" not in sink.calls


# ================================================================ Risk 2: one refused page, one count

def _owner_for(tmp_path, reason):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    m = _m()
    sink = _Sink([False])
    if reason == "overflow":
        sink.channels = {f"c{i:02d}": str(i + 1) for i in range(m.MAX_SINKS - 1)}
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    if reason == "full":
        svc.incidents.cap = 1
        assert svc.alert("critical", _TTITLE, "first", key="probe-stop:sa-probe-000000000009")
    return svc


@pytest.mark.parametrize("path", ["direct", "worker", "worker_final"])
@pytest.mark.parametrize("reason", ["full", "overflow", "rules"])
def test_b16_r2_each_refused_page_is_counted_exactly_once(tmp_path, reason, path):
    from stock_agent.alerts import Severity
    m = _m()
    svc = _owner_for(tmp_path, reason)
    inc = svc.incidents
    expect = {"full": m.DEGRADED_FULL, "overflow": m.DEGRADED_REFUSED, "rules": m.DEGRADED_REFUSED}[reason]
    ch = "bad key!" if reason == "rules" else None

    def page():
        return inc.enqueue(Severity.CRITICAL, _TTITLE, "refused page", "probe-stop:sa-probe-000000000001", None,
                           channel_key=ch)
    if path == "direct":
        assert page() is m.Admission.REFUSED
        rep = run(inc.stop())
    else:
        t = threading.Thread(target=page)
        t.start()
        t.join()
        if path == "worker":
            inc._ingest()
        rep = run(inc.stop())
    assert rep["refused"] == {expect: 1}, rep["refused"]


def test_b16_r2_a_page_refused_after_the_seal_is_counted_once(tmp_path):
    m = _m()
    svc = _owner_for(tmp_path, "none")
    run(svc.incidents.stop())
    assert svc.alert("critical", _TTITLE, "late", key=_TKEY) is m.Admission.REFUSED
    assert {k: v for k, v in svc.incidents.refused.items() if v} == {m.DEGRADED_STOPPED: 1}


# ================================================================ Security on B15 (A) / (B)

class _RaisingChannels:
    token = "synthetic"

    def __init__(self):
        self.calls = []

    @property
    def channels(self):
        raise RuntimeError("synthetic unreadable channels")

    def options_channel(self, _k):
        return ""


class _RaisingTg:
    def __init__(self):
        self.calls = []

    @property
    def enabled(self):
        raise RuntimeError("synthetic unreadable telegram")


@pytest.mark.parametrize("which", ["channels", "telegram"])
def test_b16_sa_raising_route_properties_never_raise_out_of_claim_load_or_drain(tmp_path, which):
    import json

    from tests.test_ibkr_b7 import _Clock, _good_item, _NoTg, _Sink, _svc_unclaimed
    from tests.test_ibkr_b12 import _write
    m = _m()
    doc = {"version": m.STORE_VERSION, "items": [_good_item(required=["discord:risk", False])], "sinks": {},
           "notices": [m.DEGRADED_FULL]}                           # an owed notice persisted by cause name
    path = _write(tmp_path, json.dumps(doc))
    d, tg = (_RaisingChannels(), _NoTg()) if which == "channels" else (_Sink([True]), _RaisingTg())
    svc = _svc_unclaimed(tmp_path, d, tg, _Clock())
    svc.claim_incident_owner()                                     # never raises; the load ran
    inc = svc.incidents
    assert inc._loaded and inc._claim_stamp is None and [it.held for it in inc.items] == [True]
    assert m.DEGRADED_FULL in inc._owed and m.DEGRADED_FULL not in inc._notices   # B17 R-N11: owed by name
    assert inc._available("discord", "discord:risk") is False or which == "telegram"
    assert inc._available("telegram", m.TELEGRAM_ROUTE) is False or which == "channels"
    for _ in range(2):
        run(inc.drain())                                           # a pass with owed notices never raises
    assert not any("one page" in c for c in d.calls)
    assert svc.alert("critical", _TTITLE, "new page", key=_TKEY) is m.Admission.REFUSED
    rep = run(inc.stop())
    assert rep["final_save"] is True and rep["pending"] == 1 and m.DEGRADED_FULL in rep["owed_notices"]
    assert json.loads(path.read_text())["items"][0]["body"] == "one page"


def test_b16_sb_an_off_thread_page_under_route_overflow_is_refused_at_the_hand_over(tmp_path):
    from stock_agent.alerts import Severity
    m = _m()
    svc = _owner_for(tmp_path, "overflow")
    inc = svc.incidents
    got = []
    t = threading.Thread(target=lambda: got.append(
        inc.enqueue(Severity.CRITICAL, _TTITLE, "worker page", "probe-stop:sa-probe-000000000001", None)))
    t.start()
    t.join()
    assert got == [m.Admission.REFUSED] and inc._q.qsize() == 0   # never told QUEUED
    rep = run(inc.stop())
    assert rep["refused"] == {m.DEGRADED_REFUSED: 1}
