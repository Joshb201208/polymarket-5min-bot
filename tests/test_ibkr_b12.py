"""B12 (Risk BLOCK on B11 119b5ea; lead rulings R-N1..R-N5). Synthetic data only."""

from __future__ import annotations

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ledger import IntentStatus
from stock_agent.probe_policy import PROBE_OBSERVED, PROBE_STOP_UNVERIFIED
from tests.test_ibkr_b11 import _ACCESSOR_RAISES, _NO_HOOK, _install_hook, _keyed, _raise_hook
from tests.test_ibkr_b11 import op_env  # noqa: F401 - the operator fixture
from tests.test_ibkr_probe_lifecycle import REF, _book, _setup, run

# ================================================================ R-H / Risk 7: the latch comes first


def _order_of_events(eng, monkeypatch):
    """Records the latch, every ledger read/write and every page in call order."""
    seen = []
    hold = eng._hold_all_writes
    monkeypatch.setattr(eng, "_hold_all_writes", lambda ref, why: (seen.append("latch"), hold(ref, why))[1])
    for name in ("get_intent", "ack_intent"):
        real = getattr(eng.ledger, name)

        def wrap(*a, _real=real, _name=name, **k):
            seen.append(_name)
            return _real(*a, **k)
        monkeypatch.setattr(eng.ledger, name, wrap)
    inner = eng._alert_fn

    def alert(sev, title, body, key=None, **kw):
        seen.append("page")
        return inner(sev, title, body, key=key)
    monkeypatch.setattr(eng, "_alert_fn", alert)
    return seen


@pytest.mark.parametrize("hook", [True, _NO_HOOK, None, _raise_hook], ids=["true", "missing", "none", "raises"])
def test_b12_rh_the_latch_precedes_every_ledger_and_page_operation(world, tmp_path, monkeypatch, hook):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    _install_hook(eng, hook)

    seen = _order_of_events(eng, monkeypatch)

    async def submit(req):
        seen.clear()                                # from the failure on
        raise BrokerError("server", "lost after send (test)", uncertain=True)
    eng.broker.submit_order = submit
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.AMBIGUOUS
    first = seen.index("latch")
    tail = seen[first:]
    assert "page" in tail and not any(x in ("page",) for x in seen[:first]), seen
    assert "get_intent" not in seen[:first] and "ack_intent" not in seen[:first], seen


@pytest.mark.parametrize("hook", [True, False, _NO_HOOK], ids=["true", "false", "missing"])
def test_b12_rh_a_failing_ledger_read_after_an_accepted_submit_keeps_the_latch_and_the_acceptance(
        world, tmp_path, monkeypatch, hook):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    keys = _keyed(eng, monkeypatch)
    real = eng._place_and_wait

    async def lost(req, **kw):
        await real(req, **kw)                       # the broker accepted: the local proof
        _install_hook(eng, hook)

        def boom(*a, **k):
            raise RuntimeError("synthetic ledger failure")
        monkeypatch.setattr(eng.ledger, "get_intent", boom)
        raise RuntimeError("synthetic failure after send")
    monkeypatch.setattr(eng, "_place_and_wait", lost)
    res = run(eng.run_ibkr_probe(_book))           # never escapes
    assert res.status == IntentStatus.AMBIGUOUS
    assert len(calls["held"]) == 1 and "after it was accepted" in calls["held"][0], calls["held"]
    assert keys == [f"probe-unknown:{REF}"]
    assert eng.alerts[0][2].endswith(f"\nObserved: {PROBE_OBSERVED['buy_failed_after_acceptance']}.")
    assert calls["verify"] == []


def test_b12_rh_a_failing_page_after_the_latch_never_escapes(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    eng.broker.probe_handed = lambda: True

    async def submit(req):
        raise BrokerError("server", "lost after send (test)", uncertain=True)
    eng.broker.submit_order = submit

    async def alert(*a, **k):
        raise RuntimeError("synthetic page failure")
    monkeypatch.setattr(eng, "alert", alert)
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.AMBIGUOUS and len(calls["held"]) == 1


@pytest.mark.parametrize("hook", [True, None, _NO_HOOK, _ACCESSOR_RAISES, 0],
                         ids=["true", "none", "missing", "accessor-raises", "zero"])
def test_b12_rh_the_scheduler_escape_path_requests_the_hold_before_the_page(hook):
    from types import SimpleNamespace

    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    seen = []

    class _Broker:
        prepare_probe = staticmethod(lambda **kw: None)
    b = _Broker()
    if hook is _ACCESSOR_RAISES:
        class _R(_Broker):
            @property
            def probe_handed(self):
                raise RuntimeError("synthetic accessor failure")
        b = _R()
    elif hook is not _NO_HOOK:
        b.probe_handed = lambda: hook

    async def alert(sev, title, body, *, key=None):
        seen.append(("page", key))

    async def probe_book(symbol, *, max_age_s=60):
        return None

    async def run_ibkr_probe(quote):
        raise RuntimeError("synthetic escape")
    engine = SimpleNamespace(run_ibkr_probe=run_ibkr_probe,
                             hold_for_unknown_probe=lambda why: seen.append(("hold", why)))
    s = SimpleNamespace(broker=b, prices=SimpleNamespace(probe_book=probe_book), _alert=alert, engine=engine,
                        _session_broker=lambda: True, _entries_enabled=lambda: True, _broker_protection_key=(1, None))
    run(Scheduler._maybe_send_probe(s))
    assert [x[0] for x in seen] == ["hold", "page"] and seen[1][1] == "ibkr-probe-send-unknown", seen
    assert "RuntimeError" in seen[0][1]


def test_b12_rh_the_scheduler_pre_handoff_path_never_holds():
    from types import SimpleNamespace

    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    seen = []

    class _Broker:
        prepare_probe = staticmethod(lambda **kw: None)
        probe_handed = staticmethod(lambda: False)

    async def alert(sev, title, body, *, key=None):
        seen.append(("page", key))

    async def probe_book(symbol, *, max_age_s=60):
        return None

    async def run_ibkr_probe(quote):
        raise RuntimeError("synthetic")
    engine = SimpleNamespace(run_ibkr_probe=run_ibkr_probe, hold_for_unknown_probe=lambda w: seen.append(("hold",)))
    s = SimpleNamespace(broker=_Broker(), prices=SimpleNamespace(probe_book=probe_book), _alert=alert, engine=engine,
                        _session_broker=lambda: True, _entries_enabled=lambda: True, _broker_protection_key=(1, None))
    run(Scheduler._maybe_send_probe(s))
    assert seen == [("page", "ibkr-probe-send")]


def test_b12_rh_hold_for_unknown_probe_only_latches(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    eng.hold_for_unknown_probe("synthetic why")
    assert len(calls["held"]) == 1 and "synthetic why" in calls["held"][0]
    assert eng.alerts == [] and _orders_none(world)


def _orders_none(world):
    return not world.alpaca.orders


@pytest.mark.parametrize("hook,capable,locked", [
    (_NO_HOOK, True, True), (None, True, True), (0, True, True), ("x", True, True), (True, True, True),
    (False, True, False),
    (_NO_HOOK, False, False), (None, False, False), (0, False, False), (False, False, False), (True, False, True)],
    ids=["missing-cap", "none-cap", "zero-cap", "str-cap", "true-cap", "false-cap",
         "missing-ord", "none-ord", "zero-ord", "false-ord", "true-ord"])
def test_b12_rh_an_unknown_hook_locks_only_a_probe_capable_broker(world, tmp_path, monkeypatch, hook, capable, locked):
    eng, _ = _setup(world, tmp_path, monkeypatch)
    if hook is not _NO_HOOK:
        eng.broker.probe_handed = lambda: hook
    elif hasattr(type(eng.broker), "probe_handed") or "probe_handed" in vars(eng.broker):
        monkeypatch.delattr(eng.broker, "probe_handed", raising=False)
        monkeypatch.setattr(eng.broker, "probe_handed", None, raising=False)
    if capable:
        if not callable(getattr(eng.broker, "prepare_probe", None)):
            monkeypatch.setattr(eng.broker, "prepare_probe", lambda **k: None, raising=False)
    else:
        monkeypatch.setattr(eng.broker, "prepare_probe", None, raising=False)
    monkeypatch.setattr(eng, "filled_probes", lambda: [])
    assert eng._probe_epoch_locked() is locked


# ================================================================ R-N1..R-N4: the incident path (B12)

def _m():
    import stock_agent.incident_delivery as m
    return m


def _write(tmp_path, text):
    import os
    p = tmp_path / "alert_incidents.json"
    p.write_text(text)
    os.chmod(p, 0o600)
    return p


def _routed_item(**over):
    from tests.test_ibkr_b7 import _good_item
    return _good_item(required=["discord:risk", False], **over)


class _Block:
    """A Discord sink whose send enters the transport, then waits on ``gate``."""
    token = "synthetic"
    channels = {"risk": "1", "announcements": "2"}

    def __init__(self):
        import asyncio
        self.calls, self.gate = [], asyncio.Event()

    def options_channel(self, _k):
        return ""

    def build_critical_mention(self, _title):
        return None, {"parse": []}

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        self.calls.append(embeds[0]["description"])          # the transport call: on the wire
        await self.gate.wait()
        return SendOutcome(ok=True)


# ---------------------------------------------------------------- item 1: the fence

def test_b12_n1_item1_a_child_past_the_boundary_never_reaches_the_transport(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoTg, _Sink, _svc2
    m = _m()
    sink = _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "page", key=_FKEY)

    async def go():
        coro = sink.send_payload_once("1", content=None, embeds=[{"description": "page"}])
        inc._state = m.STOPPING                       # the boundary passes before the child runs
        with pytest.raises(m._Fenced):
            await inc._fenced(coro)
    run(go())
    assert sink.calls == []                           # the transport was never called


def test_b12_n1_item1_a_send_already_on_the_wire_is_reported_unresolved_never_fenced(tmp_path):
    import asyncio

    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoTg, _svc2
    sink = _Block()
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "page", key=_FKEY)

    async def go():
        svc.start_incident_delivery()
        for _ in range(50):
            if sink.calls:
                break
            await asyncio.sleep(0.01)
        assert sink.calls == ["page"]                 # past the fence: on the wire
        return await svc.stop_incident_delivery()
    rep = run(go())
    assert rep["unresolved"] == ["discord:risk"] and rep["pending"] == 1
    assert [it.discord_done for it in inc.items] == [False]       # never counted as delivered
    from tests.test_ibkr_b10 import _store
    assert "discord:risk" in _store(tmp_path)["sinks"]            # the in-flight marker is durable


# ---------------------------------------------------------------- item 2: load in the claim

def test_b12_n1_item2_the_store_is_loaded_inside_the_claim_and_never_lazily(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc_unclaimed
    _write(tmp_path, _doc([_routed_item()]))
    svc = _svc_unclaimed(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.incidents.items == []                 # not the owner: nothing loaded, ever
    svc.claim_incident_owner()
    assert [it.event.body for it in svc.incidents.items] == ["one page"]


def test_b12_n1_item2_one_item_over_the_cap_refuses_the_store_never_slices(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc2
    m = _m()
    items = [_routed_item(id=f"alrt-{i:016d}", key=f"probe-stop:sa-probe-{i:012d}",
                          page_digest=m.page_digest(f"probe-stop:sa-probe-{i:012d}", "critical",
                                                    "IBKR: probe stop unverified", "one page"))
             for i in range(m.MAX_ITEMS + 1)]
    from tests.test_ibkr_b7 import _FTITLE
    for d in items:
        d["page_digest"] = m.page_digest(d["key"], "critical", _FTITLE, "one page")
    _write(tmp_path, _doc(items))
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    inc = svc.incidents
    assert inc.items == [] and inc.load_refused is True and m.DEGRADED_STORE in inc.causes
    assert (tmp_path / "alert_incidents.json.rejected").exists()   # kept aside, count unknown
    rep = run(inc.stop())
    assert rep["load_refused"] is True


def test_b12_n1_item2_exactly_the_cap_loads_in_full(tmp_path):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _doc, _NoTg, _Sink, _svc2
    m = _m()
    items = [_routed_item(id=f"alrt-{i:016d}", key=f"probe-stop:sa-probe-{i:012d}") for i in range(m.MAX_ITEMS)]
    for d in items:
        d["page_digest"] = m.page_digest(d["key"], "critical", _FTITLE, "one page")
    _write(tmp_path, _doc(items))
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert len(svc.incidents.items) == m.MAX_ITEMS and svc.incidents.load_refused is False


def test_b12_n1_item2_a_malformed_store_is_reported_load_refused_in_the_stop_report(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    _write(tmp_path, "{broken")
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    rep = run(svc.incidents.stop())
    assert rep["load_refused"] is True and rep["pending"] == 0     # never "clean"


# ---------------------------------------------------------------- item 3: owed notices

def test_b12_n1_item3_an_owed_notice_is_kept_until_an_exactly_true_ack(tmp_path):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _NoTg, _persist, _Sink, _svc2
    m = _m()
    sink = _Sink([1])                                 # truthy, not True
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    svc.incidents.cap = 0
    assert not svc.alert("critical", _FTITLE, "refused", key="probe-stop:sa-probe-000000000001")
    for _ in range(3):
        run(svc.incidents.drain())
    assert m.DEGRADED_FULL in svc.incidents._notices and m.DEGRADED_FULL_TEXT in sink.calls
    _persist(svc)
    from tests.test_ibkr_b10 import _store
    assert _store(tmp_path)["notices"] == [m.DEGRADED_FULL]
    assert svc.outbox == []                           # never the ordinary path


def test_b12_n1_item3_an_ordinary_write_failure_never_loses_the_owed_notice(tmp_path, monkeypatch):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _NoTg, _Sink, _svc2
    m = _m()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    svc.config.ALERT_OUTBOX_MAX_ITEMS = 1
    svc.alert("warning", "Ordinary", "fills the ordinary queue", key="ord-0")
    monkeypatch.setattr(svc, "_save", lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic")))
    svc.incidents.cap = 0
    assert not svc.alert("critical", _FTITLE, "refused", key="probe-stop:sa-probe-000000000001")
    assert list(svc.incidents._notices) == [m.DEGRADED_FULL]
    assert [it.event.body for it in svc.outbox] == ["fills the ordinary queue"]


# ---------------------------------------------------------------- item 5 / R-N2: the hand-over

def test_b12_n1_item5_a_full_hand_over_is_a_refused_full_counter_and_never_blocks(tmp_path, caplog):
    import threading
    import time

    from tests.test_ibkr_b7 import _FTITLE, _Clock, _NoTg, _Sink, _svc2
    m = _m()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    inc = svc.incidents
    out, took = [], []

    def worker():
        for i in range(m.MAX_ITEMS + 5):
            t0 = time.monotonic()
            out.append(svc.alert("critical", _FTITLE, f"p{i}", key=f"probe-stop:sa-probe-{i:012d}"))
            took.append(time.monotonic() - t0)
    th = threading.Thread(target=worker)
    with caplog.at_level("DEBUG"):
        th.start()
        th.join()
    assert out[:m.MAX_ITEMS] == [m.Admission.QUEUED_NOT_DURABLE] * m.MAX_ITEMS
    assert out[m.MAX_ITEMS:] == [m.Admission.REFUSED] * 5 and inc.refused[m.DEGRADED_FULL] == 5
    assert max(took) < 0.25 and not [r for r in caplog.records if r.thread == th.ident]
    assert inc.items == [] and not inc.causes                      # the worker changed no state
    inc._ingest()
    assert len(inc.items) == m.MAX_ITEMS and m.DEGRADED_FULL in inc.causes


def test_b12_n2_the_stop_report_carries_the_worker_count_and_clears_the_exit_count(tmp_path, capsys, monkeypatch):
    import threading
    import weakref

    from tests.test_ibkr_b7 import _FTITLE, _Clock, _NoTg, _Sink, _svc2
    m = _m()
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    inc = svc.incidents
    inc.cap = 0
    th = threading.Thread(target=lambda: svc.alert("critical", _FTITLE, "w", key="probe-stop:sa-probe-000000000001"))
    th.start()
    th.join()
    rep = run(inc.stop())
    assert rep["refused"] == {m.DEGRADED_FULL: 1}
    monkeypatch.setattr(m, "_INSTANCES", weakref.WeakSet([inc]))
    capsys.readouterr()
    m._exit_line()
    assert capsys.readouterr().err == ""                         # reported once, by the stop report


# ---------------------------------------------------------------- R-N3: the route freeze

def test_b12_n3_an_epoch_change_holds_the_record_pages_plainly_and_never_retires(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc_unclaimed
    m = _m()
    _write(tmp_path, _doc([_routed_item()]))
    sink = _Sink([True])
    svc = _svc_unclaimed(tmp_path, sink, _NoTg(), _Clock())
    svc.config.ALERT_ROUTE_EPOCH = 1                  # the operator bumped it
    svc.claim_incident_owner()
    [it] = svc.incidents.items
    assert it.held is True and m.DEGRADED_ROUTE in svc.incidents.causes
    for _ in range(3):
        run(svc.incidents.drain())
    assert "one page" not in sink.calls and m.DEGRADED_ROUTE_TEXT in sink.calls   # paged plainly
    assert len(svc.incidents.items) == 1                                          # never retired
    # the configuration restored: the record is sent and retired
    sink2 = _Sink([True])
    again = _svc_unclaimed(tmp_path, sink2, _NoTg(), _Clock())
    again.claim_incident_owner()
    run(again.incidents.drain())
    assert "one page" in sink2.calls and again.incidents.items == []


def test_b12_n3_a_route_name_change_holds_the_record(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc2
    m = _m()
    _write(tmp_path, _doc([_routed_item()]))
    sink = _Sink([True])
    sink.channels = {"risk": "1"}                     # "announcements" removed
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    assert [it.held for it in svc.incidents.items] == [True] and m.DEGRADED_ROUTE in svc.incidents.causes
    run(svc.incidents.drain())
    assert "one page" not in sink.calls


def test_b12_n3_a_b11_store_loads_every_record_held(tmp_path):
    import json

    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc2
    m = _m()
    d = _routed_item()
    d.pop("route_names")
    d.pop("route_epoch")
    _write(tmp_path, json.dumps({"version": m.STORE_VERSION_B11, "items": [d], "sinks": {}, "notices": []}))
    sink = _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    assert [it.held for it in svc.incidents.items] == [True] and svc.incidents.load_refused is False
    run(svc.incidents.drain())
    assert "one page" not in sink.calls


@pytest.mark.parametrize("names,epoch", [(["discord:risk", "zz bad"], 0), (["discord:b", "discord:a"], 0),
                                         (["discord:risk"], 10_000), (["discord:risk"], "0")])
def test_b12_n3_a_malformed_route_stamp_refuses_the_store(tmp_path, names, epoch):
    from tests.test_ibkr_b7 import _Clock, _doc, _NoTg, _Sink, _svc2
    _write(tmp_path, _doc([_routed_item(route_names=names, route_epoch=epoch)]))
    svc = _svc2(tmp_path, _Sink([False]), _NoTg(), _Clock())
    assert svc.incidents.items == [] and svc.incidents.load_refused is True


def test_b12_n3_security_the_store_holds_only_route_names_and_a_small_epoch(tmp_path):
    from stock_agent.config import Config
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _persist, _Sink, _svc2, _Tg
    sink = _Sink([False])
    sink.channels = {"risk": "100000000000000001", "announcements": "100000000000000002"}
    svc = _svc2(tmp_path, sink, _Tg([False]), _Clock())
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    _persist(svc)
    raw = (tmp_path / "alert_incidents.json").read_text()
    assert "100000000000000001" not in raw and "synthetic" not in raw
    from tests.test_ibkr_b10 import _store
    [d] = _store(tmp_path)["items"]
    assert d["route_names"] == ["discord:announcements", "discord:risk", "telegram"] and d["route_epoch"] == 0
    with pytest.raises(Exception):
        Config(ALERT_ROUTE_EPOCH=10_000)


# ---------------------------------------------------------------- Risk on R-N3 (3): floors survive

def test_b12_n3_risk3_an_epoch_bump_with_an_empty_queue_never_shortens_a_floor(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoTg, _Out, _persist, _svc_unclaimed
    clock = _Clock()

    def mk(sink, epoch):
        s = _svc_unclaimed(tmp_path, sink, _NoTg(), clock)
        s.incidents._mono = lambda: clock().timestamp()
        s.config.ALERT_ROUTE_EPOCH = epoch
        s.claim_incident_owner()
        return s
    svc = mk(_Out(ok=False, status_code=429, retry_after_sec=3600.0, error="x"), 0)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    run(svc.incidents.drain())
    svc.incidents.items = []                          # the queue is empty
    svc.incidents._dirty = True
    _persist(svc)
    for epoch in (1, 0):                              # a bump, then a drop
        again = mk(_Out(ok=True), epoch)
        st = again.incidents._sinks_state["discord:risk"]
        assert st.rate_at >= clock().timestamp() + 3600 - 1
        again.incidents._dirty = True
        _persist(again)


def test_b12_n3_risk3_a_destination_reintroduced_under_a_new_alias_stays_gated(tmp_path):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _NoTg, _Out, _persist, _svc2
    m = _m()
    clock = _Clock()
    old = _Out(ok=False, status_code=429, retry_after_sec=3600.0, error="x")
    old.channels = {"risk": "1"}
    svc = _svc2(tmp_path, old, _NoTg(), clock)
    svc.alert("critical", _FTITLE, "page", key="probe-stop:sa-probe-000000000001")
    run(svc.incidents.drain())
    svc.incidents.items = []
    svc.incidents._dirty = True
    _persist(svc)
    new = _Out(ok=True)
    new.channels = {"alerts-risk": "1"}               # the same destination, a new alias
    again = _svc2(tmp_path, new, _NoTg(), clock)
    assert set(again.incidents._sinks_state) == {m.DISCORD_GLOBAL}
    again.alert("critical", _FTITLE, "next", key="probe-stop:sa-probe-000000000002", channel_key="alerts-risk")
    run(again.incidents.drain())
    assert new.calls == []                            # the stored floor still gates every Discord route


# ---------------------------------------------------------------- R-N4: one Discord floor, a closed set

def test_b12_n4_a_floor_on_one_discord_route_gates_the_others_and_never_telegram(tmp_path):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _Out, _svc2, _Tg
    clock = _Clock()
    d = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="x")
    tg = _Tg([True])
    svc = _svc2(tmp_path, d, tg, clock)
    svc.alert("critical", _FTITLE, "risk page", key="probe-stop:sa-probe-000000000001", mirror_telegram=False)
    run(svc.incidents.drain())
    svc.alert("info", _FTITLE, "announcements page", key="probe-stop:sa-probe-000000000002",
              channel_key="announcements", mirror_telegram=True)
    run(svc.incidents.drain())
    assert d.calls == ["risk page"] and tg.calls                 # Discord gated; Telegram independent


def test_b12_n4_more_discord_routes_than_the_closed_set_are_refused_at_the_claim(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoTg, _Sink, _svc2
    m = _m()
    sink = _Sink([True])
    sink.channels = {f"c{i:02d}": str(i + 1) for i in range(m.MAX_SINKS - 1)}
    svc = _svc2(tmp_path, sink, _NoTg(), _Clock())
    assert svc.alert("critical", _FTITLE, "page", key=_FKEY) is m.Admission.REFUSED
    assert m.DEGRADED_REFUSED in svc.incidents.causes and svc.incidents.items == []


def test_b12_n4_at_the_closed_set_every_floor_and_the_telegram_marker_persist(tmp_path):
    from tests.test_ibkr_b7 import _FTITLE, _Clock, _Out, _persist, _svc2, _Tg
    m = _m()
    d = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="x")
    d.channels = {f"c{i:02d}": str(i + 1) for i in range(m.MAX_SINKS - 2)}
    svc = _svc2(tmp_path, d, _Tg([False]), _Clock())
    inc = svc.incidents
    for r in d.channels:
        inc._sink(f"discord:{r}").rate_entry, inc._sink(f"discord:{r}").rate_at = inc._rate_entry(600.0)
    svc.alert("critical", _FTITLE, "page", key="probe-stop:sa-probe-000000000001", channel_key="c00",
              mirror_telegram=True)
    run(inc.drain())                                  # Telegram is sent (its marker), Discord gated
    inc._sink("telegram").marker, _ = inc._rate_entry(300.0)
    inc._sink("telegram").marker_done = False
    inc._dirty = True
    _persist(svc)
    from tests.test_ibkr_b10 import _store
    sinks = _store(tmp_path)["sinks"]
    assert "telegram" in sinks and len([k for k in sinks if k.startswith("discord:")]) == m.MAX_SINKS - 2


# ---------------------------------------------------------------- item 7: the raw receipt

def test_b12_n1_item7_a_telegram_1_with_a_discord_true_is_not_delivered(tmp_path):
    from stock_agent import ibkr_operator as op
    from tests.test_ibkr_b11 import _ordinary_svc, _RecDiscord, _RecTg
    d, tg = _RecDiscord("t", {"risk": "1"}, True), _RecTg(True, 1)
    svc = _ordinary_svc(tmp_path, d, tg)
    svc.alert("critical", "IBKR operator action", "line", key="ibkr-operator:hold-all-writes:1", mirror_telegram=True)
    [item] = list(svc.outbox)
    raw = op.record_raw(svc)
    run(svc.flush())
    got = op.hold_receipt(svc, item, raw)
    assert got["telegram"] == "not delivered" and got["overall"] == "partial"
    item.telegram_done = True                         # even a forged flag: the raw value decides
    assert op.hold_receipt(svc, item, raw)["telegram"] == "not delivered"


# ---------------------------------------------------------------- item 2: the operator's one finally

def test_b12_n1_item2_a_raising_client_close_still_seals_and_states_three_facts(tmp_path, op_env):
    from tests.test_ibkr_b7 import _Sink
    from tests.test_ibkr_b11 import _non_owner, _OpAlerts
    env = op_env
    sink = _Sink([True])
    svc = _non_owner(tmp_path, sink)
    env.alerts = _OpAlerts(svc)

    def factory(config):
        c = env.factory(config)

        async def act(**_k):
            c.session.alert("critical", "IBKR: write interlock", "interlock page", "ibkr:write-interlock")
            raise RuntimeError("synthetic refusal after the page")

        async def bad_close():
            raise RuntimeError("synthetic close failure")
        c.entry_stage_action = act
        c.aclose = bad_close
        return c
    code, body = env("--by", "operator", "clear-rollback", factory=factory)
    assert svc.incidents.sealed and body["incident_delivery"]["final_save"] is True
    assert sink.calls == ["interlock page"]                     # the incident pass still ran
    facts = body["facts"]
    assert facts["cleanup_failed"] == ["client close"] and facts["state_change"] == "unknown"   # it raised: never "not done"
    assert facts["notification"] == "none" and facts["durability"] == "incident store saved"
    assert facts["abandoned"] is False
    assert not any("quiescen" in str(v) for v in body.values())


# ================================================================ Test note (b): reminder bodies
# A reminder body that changes per tick breaks the episode (new digest = new item) and would fill
# the bounded queue and then be refused as FULL. Every production raise of an inventory key is
# pinned here: its title and body are built ONLY from string literals and the fixed
# PROBE_STOP_UNVERIFIED constant. Two producers derive their body from state and are a CLOSED,
# named exemption (each fixed per incident, not per tick): the post-probe latch text and the
# probe-stop:<ref> re-proof page (which is in the inventory only while its identity is None).
_REMINDER_DERIVED = {("scheduler.py", "ibkr-post-probe-held"), ("execution.py", "probe-stop:<ref>")}


def _reminder_raises():
    import ast
    import pathlib
    import stock_agent.incident_delivery as m
    root = pathlib.Path(__file__).parents[1] / "stock_agent"
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            kw = {k.arg: k.value for k in node.keywords if k.arg}
            key = kw.get("key")
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                name = key.value
                if not m.in_reminder_inventory(name, None):
                    continue
            elif isinstance(key, ast.JoinedStr) and key.values and isinstance(key.values[0], ast.Constant) \
                    and str(key.values[0].value).startswith(m.REMINDER_UNTYPED_PREFIX):
                name = f"{m.REMINDER_UNTYPED_PREFIX}<ref>"
            else:
                continue
            yield path.name, name, node


def _fixed_text(node) -> bool:
    import ast
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Name):
        return node.id == "PROBE_STOP_UNVERIFIED"
    if isinstance(node, ast.JoinedStr):
        return all(_fixed_text(v.value if isinstance(v, ast.FormattedValue) else v) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _fixed_text(node.left) and _fixed_text(node.right)
    return False


def test_b12_note_b_every_production_reminder_body_is_constant_per_key():
    from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED
    import stock_agent.incident_delivery as m
    assert PROBE_STOP_UNVERIFIED == "Status or coverage unverified."
    seen, derived = set(), set()
    for fname, name, call in _reminder_raises():
        assert len(call.args) == 3, (fname, name)               # (severity, title, body)
        title, body = call.args[1], call.args[2]
        if (fname, name) in _REMINDER_DERIVED:
            derived.add((fname, name))
            continue
        assert _fixed_text(title) and _fixed_text(body), (fname, name)
        seen.add(name)
    assert derived == _REMINDER_DERIVED                           # the exemption is closed and live
    assert seen == m.REMINDER_KEYS - {"ibkr-post-probe-held"}     # every other inventory key is pinned
