"""B17 (Risk BLOCK on B16 21c9349; lead R-N9). Synthetic data only."""

from __future__ import annotations

import json

import pytest

from tests.test_ibkr_probe_lifecycle import run

_RKEY, _RTITLE = "ibkr-post-probe-held", "IBKR: writes held after the probe"   # a reminder-inventory key


def _m():
    import stock_agent.incident_delivery as m
    return m


class _BreakableClock:
    """A REAL injected wall clock that raises while ``broken``."""

    def __init__(self):
        from tests.test_ibkr_b7 import _Clock
        self.inner, self.broken = _Clock(), False

    def __call__(self):
        if self.broken:
            raise RuntimeError("synthetic clock failure")
        return self.inner()

    def advance(self, s):
        self.inner.advance(s)


def _unclaimed(tmp_path, sink, clock):
    from tests.test_ibkr_b7 import _NoTg, _svc_unclaimed
    return _svc_unclaimed(tmp_path, sink, _NoTg(), clock)


def _items_on_disk(tmp_path):
    return json.loads((tmp_path / "alert_incidents.json").read_text())["items"]


# ================================================================ R-N9 (2): _cause_on is total

def test_b17_2_a_raising_clock_at_the_claim_keeps_owner_loaded_and_the_debt(tmp_path):
    from tests.test_ibkr_b7 import _doc, _Sink
    from tests.test_ibkr_b12 import _routed_item, _write
    m = _m()
    _write(tmp_path, _doc([_routed_item()]))
    before = _items_on_disk(tmp_path)
    clock, sink = _BreakableClock(), _Sink([True])
    svc = _unclaimed(tmp_path, sink, clock)
    svc.config.ALERT_ROUTE_EPOCH = 1                               # the old-stamp page is held
    clock.broken = True
    svc.claim_incident_owner()                                     # no exception out
    inc = svc.incidents
    assert inc._is_owner is True and inc._loaded is True
    assert [it.held for it in inc.items] == [True] and m.DEGRADED_ROUTE in inc.causes
    assert m.DEGRADED_ROUTE not in inc._notices and m.DEGRADED_ROUTE in inc._notice_docs()   # owed by name
    run(inc.drain())
    assert sink.calls == []
    clock.broken = False                                           # the clock recovers
    for _ in range(3):
        run(inc.drain())
    assert sink.calls.count(m.DEGRADED_ROUTE_TEXT) == 1           # delivered once
    rep = run(inc.stop())
    assert rep["final_save"] is True and rep["held"] == 1
    assert _items_on_disk(tmp_path) == before                     # the page record byte-for-byte


def test_b17_2_an_owed_notice_on_disk_with_a_raising_clock_at_the_load_stays_owed(tmp_path):
    from tests.test_ibkr_b7 import _Sink
    from tests.test_ibkr_b10 import _store
    from tests.test_ibkr_b12 import _write
    m = _m()
    _write(tmp_path, json.dumps({"version": m.STORE_VERSION, "items": [], "sinks": {},
                                 "notices": [m.DEGRADED_FULL]}))
    clock, sink = _BreakableClock(), _Sink([True])
    svc = _unclaimed(tmp_path, sink, clock)
    clock.broken = True
    svc.claim_incident_owner()
    inc = svc.incidents
    assert inc._is_owner and inc._loaded and inc._notices == {} and inc._owed == {m.DEGRADED_FULL}
    run(inc.drain())
    assert sink.calls == []
    run(inc.stop())
    assert _store(tmp_path)["notices"] == [m.DEGRADED_FULL]       # the debt persisted by cause name
    clock.broken = False
    again = _unclaimed(tmp_path, sink, clock)
    again.claim_incident_owner()
    run(again.incidents.drain())
    assert sink.calls == [m.DEGRADED_FULL_TEXT]


# ================================================================ R-N9 (1): a refused reminder is REFUSED

def _cap1_with_delivered_reminder(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    m = _m()
    clock = _Clock()
    sink = _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    inc = svc.incidents
    inc.cap = 1
    svc.config.ALERT_CRITICAL_REMIND_SEC = 60                        # config: inside EPISODE_GAP_S: the episode holds
    assert svc.critical_remind_sec < m.EPISODE_GAP_S
    assert svc.alert("critical", _RTITLE, "held", key=_RKEY)
    run(inc.drain())
    assert inc.items == [] and _RKEY in inc._episodes                # delivered; the episode remains
    assert svc.alert("critical", "IBKR: write interlock", "other", key="ibkr:write-interlock")
    assert len(inc.items) == inc.cap                                 # the queue is full
    journal = []
    real = svc._record_journal

    def rec(ev, **kw):
        journal.append(kw.get("suppressed", False))
        return real(ev, **kw)
    svc._record_journal = rec
    return m, svc, inc, clock, journal


def test_b17_1_a_due_reminder_refused_at_capacity_is_refused_counted_once_and_not_suppressed(tmp_path):
    m, svc, inc, clock, journal = _cap1_with_delivered_reminder(tmp_path)
    ep = inc._episodes[_RKEY]
    total = ep.suppressed_total
    clock.advance(float(svc.critical_remind_sec) + 1)               # the reminder is due
    got = svc.alert("critical", _RTITLE, "held", key=_RKEY)
    assert got is m.Admission.REFUSED and _RKEY not in inc._episodes   # existing: a refusal ends it
    assert {k: v for k, v in inc.refused.items() if v} == {m.DEGRADED_FULL: 1}
    assert m.DEGRADED_FULL in inc.causes and True not in journal and ep.suppressed_total == total


def test_b17_1_control_an_in_interval_identical_raise_stays_suppressed_and_uncounted(tmp_path):
    m, svc, inc, clock, journal = _cap1_with_delivered_reminder(tmp_path)
    clock.advance(1)
    got = svc.alert("critical", _RTITLE, "held", key=_RKEY)
    assert got is m.Admission.SUPPRESSED
    assert {k: v for k, v in inc.refused.items() if v} == {} and journal == [True]


# ================================================================ lead rulings on the B17 prep

def test_b17_2_the_load_never_replaces_a_notice_that_already_exists(tmp_path):
    from tests.test_ibkr_b7 import _Sink
    from tests.test_ibkr_b12 import _write
    m = _m()
    _write(tmp_path, json.dumps({"version": m.STORE_VERSION, "items": [], "sinks": {},
                                 "notices": [m.DEGRADED_RESET]}))
    sink = _Sink([True])
    svc = _unclaimed(tmp_path, sink, _BreakableClock())
    inc = svc.incidents
    inc.reset_failed("ibkr:write-interlock")                       # a REAL pre-claim cause (owner thread)
    first = inc._notices[m.DEGRADED_RESET]
    svc.claim_incident_owner()
    assert inc._notices[m.DEGRADED_RESET] is first                 # parity: never replaced on load
    run(inc.drain())
    assert sink.calls == [m.DEGRADED_RESET_TEXT]


# ================================================================ R-N10: ONE monotonic read per claim

_BOOT = "00000000-0000-4000-8000-000000000001"


def _floored_store(tmp_path, mono0):
    from datetime import datetime, timezone

    from stock_agent.incident_delivery import _iso
    from tests.test_ibkr_b7 import _doc
    from tests.test_ibkr_b12 import _routed_item, _write
    entry = {"boot_id": _BOOT, "mono_deadline_ns": int(round((mono0 + 300.0) * 1e9)), "wait_s": 600.0,
             "not_before_at": _iso(datetime(2026, 12, 4, 15, 5, tzinfo=timezone.utc))}
    return _write(tmp_path, _doc([_routed_item()], {"discord:risk": entry}))


def _reader(tmp_path, mono):
    from tests.test_ibkr_b7 import _Sink
    svc = _unclaimed(tmp_path, _Sink([True]), _BreakableClock())
    svc.incidents._mono = mono                                     # a REAL monotonic time source
    svc.incidents._boot = svc.incidents._boot_w = _BOOT
    return svc


def test_b17_3_i_a_raising_monotonic_clock_fails_the_claim_before_anything_is_read(tmp_path):
    path = _floored_store(tmp_path, 5000.0)
    before = path.read_bytes()

    def mono():
        raise RuntimeError("synthetic monotonic failure")
    svc = _reader(tmp_path, mono)
    inc = svc.incidents
    flags = (inc._claim_stamp, inc._route_overflow, inc._loaded, inc.load_refused, dict(inc._sinks_state))
    with pytest.raises(RuntimeError):
        svc.claim_incident_owner()
    assert inc._is_owner is False and inc.items == [] and inc._causes == set()
    assert (inc._claim_stamp, inc._route_overflow, inc._loaded, inc.load_refused, dict(inc._sinks_state)) == flags
    assert path.read_bytes() == before                             # byte-identical, never renamed
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("alert_incidents")) == \
        ["alert_incidents.json"]                                   # no .rejected
    assert inc._save() is False and path.read_bytes() == before    # a non-owner never writes


def test_b17_3_ii_a_later_claim_with_a_working_clock_loads_the_page_and_its_floors(tmp_path):
    m = _m()
    mono0 = 5000.0
    path = _floored_store(tmp_path, mono0)
    before = path.read_bytes()

    def broken():
        raise RuntimeError("synthetic monotonic failure")
    svc = _reader(tmp_path, broken)
    with pytest.raises(RuntimeError):
        svc.claim_incident_owner()
    assert path.read_bytes() == before
    svc.incidents._mono = lambda: mono0                             # the clock recovers
    svc.claim_incident_owner()
    inc = svc.incidents
    assert inc._is_owner is True and inc._loaded is True and inc.load_refused is False
    assert len(inc.items) == 1 and not inc.items[0].held
    st = inc._sinks_state["discord:risk"]
    assert st.rate_at == pytest.approx(mono0 + 300.0) and st.rate_entry["wait_s"] == 600.0


def test_b17_3_iii_the_claim_reads_the_monotonic_clock_exactly_once(tmp_path):
    reads = []
    _floored_store(tmp_path, 5000.0)

    def mono():
        reads.append(1)
        return 5000.0
    svc = _reader(tmp_path, mono)
    svc.claim_incident_owner()
    assert svc.incidents._loaded is True and len(svc.incidents.items) == 1
    assert len(reads) == 1                                         # ONE read per claim
    svc.claim_incident_owner()                                     # already the owner: no read at all
    assert len(reads) == 1


# ================================================================ R-N11: unreadable is NOT empty

class _FlakyChannels:
    """A REAL Discord reporter whose ``channels`` property raises while ``broken``."""
    token = "synthetic"

    def __init__(self):
        from tests.test_ibkr_b7 import _Sink
        self.inner, self.broken = _Sink([True]), False
        self.calls = self.inner.calls

    @property
    def channels(self):
        if self.broken:
            raise RuntimeError("synthetic unreadable channels")
        return self.inner.channels

    def options_channel(self, k):
        return self.inner.options_channel(k)

    def build_critical_mention(self, title):
        return self.inner.build_critical_mention(title)

    async def send_payload_once(self, ch, **kw):
        return await self.inner.send_payload_once(ch, **kw)


def test_b17_4_an_unreadable_route_at_admission_is_refused_counted_once_and_not_queued(tmp_path, caplog):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _svc2
    m = _m()
    d = _FlakyChannels()
    svc = _svc2(tmp_path, d, _NoTg(), _Clock())
    inc = svc.incidents
    run(inc.drain())
    saved = (tmp_path / "alert_incidents.json").read_bytes() if (tmp_path / "alert_incidents.json").exists() else None
    d.broken = True
    got = svc.alert("critical", "IBKR: write interlock", "held", key="ibkr:write-interlock")
    assert got is m.Admission.REFUSED and not got
    assert {k: v for k, v in inc.refused.items() if v} == {m.DEGRADED_REFUSED: 1}
    assert inc.items == [] and m.DEGRADED_REFUSED in inc.causes      # no cap slot taken
    stored = (tmp_path / "alert_incidents.json").read_bytes() if (tmp_path / "alert_incidents.json").exists() else None
    assert stored == saved                                         # nothing persisted
    assert "RuntimeError" in caplog.text and "synthetic unreadable channels" not in caplog.text
    d.broken = False                                               # the property is restored
    got = svc.alert("critical", "IBKR: write interlock", "held", key="ibkr:write-interlock")
    assert got
    for _ in range(3):
        run(inc.drain())
    assert "held" in d.calls


def test_b17_4_an_unreadable_route_at_a_notice_build_keeps_it_owed(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _svc2
    m = _m()
    d = _FlakyChannels()
    svc = _svc2(tmp_path, d, _NoTg(), _Clock())
    inc = svc.incidents
    d.broken = True
    inc.reset_failed("ibkr:write-interlock")                       # a REAL cause with a notice
    assert m.DEGRADED_RESET not in inc._notices and m.DEGRADED_RESET in inc._owed
    run(inc.drain())
    assert d.calls == []
    d.broken = False
    for _ in range(3):
        run(inc.drain())
    assert d.calls.count(m.DEGRADED_RESET_TEXT) == 1


def test_b17_4_control_a_readable_empty_configuration_still_queues_with_no_sink(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    m = _m()
    d = _Sink([True])
    d.token = ""                                                   # readable, genuinely empty
    svc = _svc2(tmp_path, d, _NoTg(), _Clock())
    inc = svc.incidents
    got = svc.alert("critical", "IBKR: write interlock", "held", key="ibkr:write-interlock")
    assert got and len(inc.items) == 1 and inc.items[0].required is None
    run(inc.drain())
    assert m.DEGRADED_NO_SINK in inc.causes and d.calls == []
    assert {k: v for k, v in inc.refused.items() if v} == {}
