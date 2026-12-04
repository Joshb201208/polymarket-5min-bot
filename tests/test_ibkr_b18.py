"""B18 (Risk on B17 437191c; lead R-N12). Synthetic data only; real stores, real raising clocks /
an OS-boundary fault (os.close); no stub of the functions under test."""

from __future__ import annotations

import os

import pytest

from tests.test_ibkr_probe_lifecycle import run

_BOOT_NOW = "00000000-0000-4000-8000-000000000001"
_BOOT_OLD = "00000000-0000-4000-8000-000000000002"
_AT = "2026-12-04T15:10:00+00:00"
_MONO0 = 5000.0
_WAIT = 600.0


def _m():
    import stock_agent.incident_delivery as m
    return m


def _floor_store(tmp_path, *, boot, deadline_ns):
    """A floor-only store (Risk note 1: no notice debt): one 600 s Discord floor, no items."""
    from tests.test_ibkr_b7 import _doc
    from tests.test_ibkr_b12 import _write
    entry = {"boot_id": boot, "mono_deadline_ns": deadline_ns, "wait_s": _WAIT, "not_before_at": _AT}
    return _write(tmp_path, _doc([], {"discord:risk": entry}))


_CASES = {
    "different_boot": (_BOOT_OLD, int(round((_MONO0 + 100.0) * 1e9)), _BOOT_NOW),
    "unknown_boot": (_BOOT_NOW, int(round((_MONO0 + 100.0) * 1e9)), None),
    "inconsistent_deadline": (_BOOT_NOW, int(round((_MONO0 + 5 * _WAIT) * 1e9)), _BOOT_NOW),
}


class _CountingClock:
    """A REAL injected wall clock: counts reads; raises while ``broken``."""

    def __init__(self, broken=False):
        from tests.test_ibkr_b7 import _Clock
        self.inner, self.broken, self.reads = _Clock(), broken, 0

    def __call__(self):
        self.reads += 1
        if self.broken:
            raise RuntimeError("synthetic wall clock failure")
        return self.inner()


def _reader(tmp_path, sink, clock, boot):
    from tests.test_ibkr_b7 import _NoTg, _svc_unclaimed
    svc = _svc_unclaimed(tmp_path, sink, _NoTg(), clock)
    inc = svc.incidents
    inc._boot = boot
    if boot is not None:
        inc._boot_w = boot
    return svc


def _rejected(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".rejected"))


# ================================================================ R-N12 (1): the restore reads NO clock

@pytest.mark.parametrize("which", ["mono_once_then_raises", "wall_clock_raises"])
@pytest.mark.parametrize("case", sorted(_CASES))
def test_b18_1_a_non_same_boot_floor_is_restored_from_the_one_claim_instant(tmp_path, case, which):
    from tests.test_ibkr_b7 import _Sink
    stored_boot, deadline_ns, boot = _CASES[case]
    _floor_store(tmp_path, boot=stored_boot, deadline_ns=deadline_ns)
    sink = _Sink([True])
    clock = _CountingClock(broken=which == "wall_clock_raises")
    svc = _reader(tmp_path, sink, clock, boot)
    inc = svc.incidents
    boot_w = inc._boot_w
    reads = []

    def mono():                                                    # valid once, then raises
        reads.append(1)
        if len(reads) > 1 and which == "mono_once_then_raises":
            raise RuntimeError("synthetic monotonic failure")
        return _MONO0
    inc._mono = mono
    svc.claim_incident_owner()                                     # completes
    assert inc._is_owner is True and inc._loaded is True and inc.load_refused is False
    assert _rejected(tmp_path) == [] and len(reads) == 1 and clock.reads == 0   # one mono, NO wall read
    g = inc._sinks_state["discord:risk"]
    assert g.rate_at == pytest.approx(_MONO0 + _WAIT)              # the FULL wait from the claim instant
    assert g.rate_entry == {"boot_id": boot_w, "mono_deadline_ns": int(round(_MONO0 * 1e9)) + int(round(_WAIT * 1e9)),
                            "wait_s": _WAIT, "not_before_at": _AT}  # same instant; audit carried forward
    if boot is None:
        assert isinstance(boot_w, str) and boot_w != _BOOT_NOW       # Risk note 3: process-unique id kept
    inc._mono = lambda: _MONO0 + 1.0                               # the clocks recover
    clock.broken = False
    assert svc.alert("critical", "IBKR: write interlock", "fresh page", key="ibkr:write-interlock")
    run(inc.drain())
    assert sink.calls == []                                        # the floor still gates a fresh page


def test_b18_1_an_out_of_range_deadline_keeps_the_zero_sentinel(tmp_path):
    from tests.test_ibkr_b7 import _Sink
    _floor_store(tmp_path, boot=_BOOT_OLD, deadline_ns=10)
    svc = _reader(tmp_path, _Sink([True]), _CountingClock(), _BOOT_NOW)
    inc = svc.incidents
    inc._mono = lambda: 10 ** 18 / 1e9                             # deadline + wait overflows the range
    svc.claim_incident_owner()
    g = inc._sinks_state["discord:risk"]
    assert g.rate_entry["mono_deadline_ns"] == 0 and g.rate_at == pytest.approx(10 ** 9 + _WAIT)   # Risk note 2


# ================================================================ R-N12 (2): the descriptor is closed once, after the result

def _faulting_close(monkeypatch):
    real, calls = os.close, []

    def close(fd):                                                 # the OS boundary: closes, then faults
        calls.append(fd)
        real(fd)
        raise OSError("synthetic close fault")
    monkeypatch.setattr(os, "close", close)
    return calls


def test_b18_2_a_close_fault_on_the_success_path_never_discards_the_parsed_store(tmp_path, monkeypatch, caplog):
    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc_unclaimed
    from tests.test_ibkr_b12 import _routed_item, _write
    path = _write(tmp_path, _doc([_routed_item()]))
    before = path.read_bytes()
    svc = _svc_unclaimed(tmp_path, _Sink([True]), _NoTg(), _Clock())
    calls = _faulting_close(monkeypatch)
    svc.claim_incident_owner()                                     # never raises
    monkeypatch.undo()
    inc = svc.incidents
    assert len(calls) == 1                                         # closed exactly once
    assert inc._is_owner and inc._loaded and inc.load_refused is False and len(inc.items) == 1
    assert _rejected(tmp_path) == [] and path.read_bytes() == before
    assert "OSError" in caplog.text and "synthetic close fault" not in caplog.text


def test_b18_2_a_close_fault_on_the_reject_path_still_sets_the_store_aside_once(tmp_path, monkeypatch, caplog):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc_unclaimed
    from tests.test_ibkr_b12 import _write
    path = _write(tmp_path, "not json")
    before = path.read_bytes()
    svc = _svc_unclaimed(tmp_path, _Sink([True]), _NoTg(), _Clock())
    calls = _faulting_close(monkeypatch)
    svc.claim_incident_owner()                                     # never raises
    monkeypatch.undo()
    inc = svc.incidents
    assert len(calls) == 1 and inc._is_owner and inc._loaded and inc.load_refused is True
    assert _rejected(tmp_path) == ["alert_incidents.json.rejected"]
    assert (tmp_path / "alert_incidents.json.rejected").read_bytes() == before
    assert "OSError" in caplog.text and "synthetic close fault" not in caplog.text
