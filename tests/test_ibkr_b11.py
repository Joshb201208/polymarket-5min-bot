"""B11 (Risk 7 on B10 9a924f1, lead ruling 22:11): M10 can no longer be bypassed.

* An ACCEPTED probe (the ledger says SUBMITTED / PARTIALLY_FILLED: the broker answered the
  submit) whose later call fails is proof of the handoff: the probe-unknown family page and
  the all-writes latch, never the generic accepted-order failure path (no cancel / protect /
  retry prose, no ``accepted-*`` key). The accepted ledger evidence stays.
* The ``probe_handed`` hook LOOKUP is guarded as well as the call (engine and scheduler).
* A raising, missing, None or non-bool hook keeps the latch, worded as a POSSIBLE handoff;
  "after its frame was handed" only when the hook says exactly True.

Synthetic data only: round prices, 0000-padded refs.
"""

from __future__ import annotations

import json

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ledger import IntentStatus
from stock_agent.probe_policy import PROBE_OBSERVED, PROBE_STOP_UNVERIFIED, is_incident_page_key
from tests.test_ibkr_probe_lifecycle import REF, _book, _setup, run

_NO_HOOK = object()
_ACCESSOR_RAISES = object()


def _raise_hook():
    raise RuntimeError("synthetic handoff hook failure")


_HOOKS = [(_NO_HOOK, "missing"), (True, "true"), (False, "false"), (None, "none"), (0, "zero"),
          ("False", "str"), (_raise_hook, "raises"), (_ACCESSOR_RAISES, "accessor-raises")]
_ERRORS = [(lambda: BrokerError("server", "poll failed after send (test)", uncertain=True), "uncertain"),
           (lambda: BrokerError("guard", "refused after send (test)"), "known"),
           (lambda: RuntimeError("synthetic failure after send"), "runtime")]

_GENERIC = ("protected", "cancel", "Retrying", "recovered", "unprotected", "remainder")


def _install_hook(eng, hook):
    if hook is _NO_HOOK:
        return
    if hook is _ACCESSOR_RAISES:
        base = type(eng.broker)

        class _Raising(base):                       # a property whose ACCESS raises
            @property
            def probe_handed(self):
                raise RuntimeError("synthetic accessor failure")
        eng.broker.__class__ = _Raising
        return
    eng.broker.probe_handed = hook if callable(hook) else (lambda: hook)


def _keyed(eng, monkeypatch):
    keys = []
    inner = eng._alert_fn

    def alert(sev, title, body, key=None, **kw):
        keys.append(key)
        return inner(sev, title, body, key=key)
    monkeypatch.setattr(eng, "_alert_fn", alert)
    return keys


def _orders(world):
    return sorted((o.side, o.type) for o in world.alpaca.orders.values())


@pytest.mark.parametrize("make_err", [e for e, _ in _ERRORS], ids=[i for _, i in _ERRORS])
@pytest.mark.parametrize("hook", [h for h, _ in _HOOKS], ids=[i for _, i in _HOOKS])
def test_b11_an_accepted_probe_then_an_error_is_the_family_path_with_the_latch(world, tmp_path, monkeypatch,
                                                                                 hook, make_err):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    keys = _keyed(eng, monkeypatch)
    real = eng._place_and_wait

    async def lost(req, **kw):
        await real(req, **kw)
        _install_hook(eng, hook)                    # the hook as seen at failure time
        raise make_err()
    monkeypatch.setattr(eng, "_place_and_wait", lost)
    res = run(eng.run_ibkr_probe(_book))
    # the uncertainty is reported; the accepted ledger evidence is kept (never re-acked)
    assert res.status == IntentStatus.AMBIGUOUS
    assert eng.ledger.get_intent(res.intent_id).status in (IntentStatus.SUBMITTED, IntentStatus.PARTIALLY_FILLED)
    # page classification and claims: ONE family page, the acceptance observation, no generic prose
    assert [(s, t) for s, t, _ in eng.alerts] == [("critical", "IBKR stage 1 probe outcome unknown")], eng.alerts
    assert keys == [f"probe-unknown:{REF}"] and is_incident_page_key(keys[0])
    body = eng.alerts[0][2]
    assert body.endswith(f"\nObserved: {PROBE_OBSERVED['buy_failed_after_acceptance']}."), body
    assert not any(w in body for w in _GENERIC), body
    assert not any(k.startswith(("accepted-", "ambiguous-", "probe-failed:")) for k in keys)
    # the latch, worded by its evidence; no further write by the failure path
    assert len(calls["held"]) == 1 and "after it was accepted" in calls["held"][0], calls["held"]
    assert calls["verify"] == [] and _orders(world) == [("buy", "limit")]      # the probe BUY only


@pytest.mark.parametrize("hook,observed,latched", [
    (True, "buy_failed_after_handoff", True),
    (_NO_HOOK, "buy_failed_after_possible_handoff", True),
    (None, "buy_failed_after_possible_handoff", True),
    (0, "buy_failed_after_possible_handoff", True),
    ("False", "buy_failed_after_possible_handoff", True),
    (_raise_hook, "buy_failed_after_possible_handoff", True),
    (_ACCESSOR_RAISES, "buy_failed_after_possible_handoff", True)],
    ids=["true", "missing", "none", "zero", "str", "raises", "accessor-raises"])
def test_b11_an_unaccepted_failed_send_words_the_handoff_by_its_evidence(world, tmp_path, monkeypatch,
                                                                          hook, observed, latched):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    keys = _keyed(eng, monkeypatch)
    _install_hook(eng, hook)

    async def submit(req):
        raise BrokerError("guard", "refused (test)")
    eng.broker.submit_order = submit
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.AMBIGUOUS == eng.ledger.get_intent(res.intent_id).status
    assert keys == [f"probe-unknown:{REF}"] and [t for _, t, _ in eng.alerts] == ["IBKR stage 1 probe outcome unknown"]
    body = eng.alerts[0][2]
    assert body.endswith(f"\nObserved: {PROBE_OBSERVED[observed]}."), body
    if observed != "buy_failed_after_handoff":
        assert "was handed" not in body and "may have been handed" in body
    assert bool(calls["held"]) is latched
    assert ("after a possible handoff" in calls["held"][0]) is (observed != "buy_failed_after_handoff")
    world.assert_no_orders()


def test_b11_only_hook_exactly_false_with_a_known_rejection_is_not_sent_and_never_latches(world, tmp_path,
                                                                                         monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    keys = _keyed(eng, monkeypatch)
    eng.broker.probe_handed = lambda: False

    async def submit(req):
        raise BrokerError("guard", "refused (test)")
    eng.broker.submit_order = submit
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.REJECTED and keys == [f"probe-failed:{REF}"] and calls["held"] == []
    assert not is_incident_page_key(keys[0])


def test_b11_the_engine_write_lock_treats_a_raising_hook_accessor_as_locked(world, tmp_path, monkeypatch):
    eng, _ = _setup(world, tmp_path, monkeypatch)
    _install_hook(eng, _ACCESSOR_RAISES)
    assert eng._probe_epoch_locked() is True


def test_b11_the_scheduler_send_failure_guards_the_hook_accessor():
    from types import SimpleNamespace

    from stock_agent.scheduler import StockAgentScheduler as Scheduler

    class _Broker:
        prepare_probe = staticmethod(lambda **kw: None)

        @property
        def probe_handed(self):
            raise RuntimeError("synthetic accessor failure")
    pages = []

    async def alert(sev, title, body, *, key=None):
        pages.append((sev, title, body, key))

    async def probe_book(symbol, *, max_age_s=60):
        return None

    async def run_ibkr_probe(quote):
        raise RuntimeError("synthetic")
    s = SimpleNamespace(broker=_Broker(), prices=SimpleNamespace(probe_book=probe_book), _alert=alert,
                        engine=SimpleNamespace(run_ibkr_probe=run_ibkr_probe), _session_broker=lambda: True,
                        _entries_enabled=lambda: True, _broker_protection_key=(1, None))
    run(Scheduler._maybe_send_probe(s))
    assert [p[3] for p in pages] == ["ibkr-probe-send-unknown"]
    assert pages[0][2].endswith(PROBE_STOP_UNVERIFIED)


def test_b11_the_unreachable_recovery_probe_missing_prose_is_gone():
    import inspect

    from stock_agent.execution import ExecutionEngine
    src = inspect.getsource(ExecutionEngine)
    assert "Check IBKR, then clear the entry intent with clear_intents." not in src
    assert src.count('key=f"probe-missing:{') == 1


# ================================================================ Risk 1 (B11): the REQUIRED destination set

def _r1_svc(tmp_path, d=None, tg=None, clock=None):
    from tests.test_ibkr_b7 import _Clock, _Sink, _svc2
    return _svc2(tmp_path, d or _Sink([True]), tg, clock or _Clock())


def _drain(svc, n=3):
    for _ in range(n):                                  # the pass budget may split the sends
        run(svc.incidents.drain())


@pytest.mark.parametrize("incident", [None, {"gen": 1}], ids=["untyped-episode", "typed"])
def test_b11_risk1_the_same_page_with_a_different_mirror_flag_is_never_suppressed(tmp_path, incident):
    from stock_agent.incident_delivery import Admission
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink, _Tg
    d, tg = _Sink([True]), _Tg([True])
    svc = _r1_svc(tmp_path, d, tg)
    assert svc.alert("critical", _FTITLE, "same body", key=_FKEY, incident=incident, mirror_telegram=False)
    _drain(svc)
    assert d.calls == ["same body"] and tg.calls == []
    r = svc.alert("critical", _FTITLE, "same body", key=_FKEY, incident=incident, mirror_telegram=True)
    assert r and r is not Admission.SUPPRESSED, r
    _drain(svc)
    assert len(tg.calls) == 1 and svc.incidents.items == []      # Telegram got the mirrored page


def test_b11_risk1_a_disabled_required_telegram_never_retires_the_item(tmp_path):
    from stock_agent.incident_delivery import DEGRADED_NO_SINK, DEGRADED_ROUTE
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _Sink, _Tg
    d, tg, clock = _Sink([True]), _Tg([False]), _Clock()
    svc = _r1_svc(tmp_path, d, tg, clock)
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY, mirror_telegram=True)
    _drain(svc, 1)
    [it] = svc.incidents.items
    assert it.discord_done is True and it.telegram_done is False and it.required == ("discord:risk", True)
    tg.enabled = False                                  # Telegram switched off after the failed send
    n = len(tg.calls)
    _drain(svc)
    assert svc.incidents.items == [it] and len(tg.calls) == n      # owed, never sent, never retired
    # risk on B12 (4): the in-process route change is caught at the choke point: HELD
    assert it.held is True and DEGRADED_ROUTE in svc.incidents.causes
    tg.enabled, tg.results = True, [True]
    clock.advance(16)                                   # past the route's 15 s backoff
    _drain(svc)
    assert svc.incidents.items == [] and len(tg.calls) == n + 1
    assert DEGRADED_NO_SINK not in svc.incidents.causes


def test_b11_risk1_a_removed_required_discord_route_never_retires_the_item(tmp_path):
    from stock_agent.incident_delivery import DEGRADED_ROUTE
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink, _Tg
    d, tg = _Sink([False]), _Tg([True])
    svc = _r1_svc(tmp_path, d, tg)
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY)
    _drain(svc, 1)
    [it] = svc.incidents.items
    assert it.telegram_done is True and it.discord_done is False
    n = len(d.calls)
    d.token = ""                                       # Discord unconfigured after the failure
    _drain(svc)
    # risk on B12 (4): the in-process route change is caught at the choke point: HELD, never sent
    assert svc.incidents.items == [it] and it.held is True and len(d.calls) == n
    assert DEGRADED_ROUTE in svc.incidents.causes


@pytest.mark.parametrize("change", ["telegram_off", "discord_off"])
def test_b11_risk1_a_restart_with_changed_routes_keeps_the_owed_destination(tmp_path, change):
    from stock_agent.incident_delivery import DEGRADED_ROUTE
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoDiscord, _NoTg, _persist, _Sink, _Tg
    clock = _Clock()
    d, tg = _Sink([True] if change == "telegram_off" else [False]), _Tg([False] if change == "telegram_off" else [True])
    svc = _r1_svc(tmp_path, d, tg, clock)
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY, mirror_telegram=True)
    _persist(svc)
    _drain(svc, 1)
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())["items"]
    assert [x["required"] for x in saved] == [["discord:risk", True]]
    # restart with the owed destination now unconfigured: kept on load, never retired
    d2 = _Sink([True]) if change == "telegram_off" else _NoDiscord([True])
    tg2 = _NoTg() if change == "telegram_off" else _Tg([True])
    again = _r1_svc(tmp_path, d2, tg2, clock)
    assert len(again.incidents.items) == 1 and again.incidents.items[0].required == ("discord:risk", True)
    _drain(again)
    # B12 lead R-N3: the route NAME set changed: HELD (never sent anywhere, never retired), paged plainly
    assert len(again.incidents.items) == 1 and again.incidents.items[0].held is True
    assert DEGRADED_ROUTE in again.incidents.causes
    assert "body" not in d2.calls + getattr(tg2, "calls", [])         # nothing re-sent, nothing sent
    # the owed destination back: delivered there, then retired
    third = _r1_svc(tmp_path, _Sink([True]), _Tg([True]), clock)
    _drain(third)
    assert third.incidents.items == []


def test_b11_risk1_an_item_admitted_with_no_destination_is_owed_and_held_after_a_route_change(tmp_path):
    """B12 lead R-N3 (supersedes the B11 late fix of ``required``): an item admitted with no
    destination stays owed (never retired, never sent); after a restart with routes configured
    its route stamp differs, so it is HELD and paged plainly, never sent and never retired."""
    from stock_agent.incident_delivery import DEGRADED_NO_SINK, DEGRADED_ROUTE
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Clock, _NoDiscord, _NoTg, _persist, _Sink
    clock = _Clock()
    d, tg = _NoDiscord([True]), _NoTg()
    svc = _r1_svc(tmp_path, d, tg, clock)
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY)
    [it] = svc.incidents.items
    assert it.required is None
    _drain(svc, 1)
    assert DEGRADED_NO_SINK in svc.incidents.causes and svc.incidents.items == [it]
    _persist(svc)
    d2 = _Sink([True])
    again = _r1_svc(tmp_path, d2, _NoTg(), clock)
    _drain(again)
    [held] = again.incidents.items
    assert held.held is True and DEGRADED_ROUTE in again.incidents.causes
    assert "body" not in d2.calls


def test_b11_risk1_the_required_set_round_trips_byte_identically(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _persist, _Sink, _Tg
    svc = _r1_svc(tmp_path, _Sink([False]), _Tg([False]))
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY, mirror_telegram=False)
    _persist(svc)
    raw = (tmp_path / "alert_incidents.json").read_bytes()
    assert json.loads(raw)["items"][0]["required"] == ["discord:risk", False]
    again = _r1_svc(tmp_path, _Sink([False]), _Tg([False]))
    assert again.incidents.items[0].required == ("discord:risk", False)
    again.incidents._dirty = True
    _persist(again)
    assert (tmp_path / "alert_incidents.json").read_bytes() == raw


# ================================================================ shared helpers (B11 D-L)

_BOOT = "b0000000-0000-0000-0000-000000000001"
_HELD = ("ibkr:all-writes-held", "IBKR: every write held")


class _Mono:
    """A settable monotonic clock (seconds) for the incident path's own timeline."""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _own(tmp_path, d=None, tg=None, clock=None, *, mono=None, boot=_BOOT):
    """An OWNER instance (the fixture process is the bot) with a pinned boot id and an optional
    independent monotonic clock."""
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink, _svc_unclaimed
    clock = clock or _Clock()
    svc = _svc_unclaimed(tmp_path, d or _Sink([True]), tg or _NoTg(), clock)
    # B12 lead R-N1 item 2: the store is loaded inside the owner claim, so the seams come first
    svc.incidents._mono = mono if mono is not None else (lambda: clock().timestamp())
    svc.incidents._boot = boot
    svc.incidents._boot_w = boot if boot is not None else svc.incidents._boot_w
    svc.claim_incident_owner()
    return svc


def _non_owner(tmp_path, d=None, tg=None, clock=None):
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    from tests.test_ibkr_b7 import _Clock, _NoTg, _Sink
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    return AlertService(cfg, discord=d or _Sink([True]), telegram=tg or _NoTg(),
                        outbox_path=tmp_path / "outbox.json", clock=clock or _Clock())


def _store_path(tmp_path):
    return tmp_path / "alert_incidents.json"


def _raw(tmp_path):
    p = _store_path(tmp_path)
    return json.loads(p.read_text()) if p.exists() else None


def _unwritable(monkeypatch, when=lambda: True):
    """The store directory refuses writes (an OSError inside the real writer) while ``when()``."""
    import stock_agent.incident_delivery as m
    real = m._ensure_safe_dir

    def guarded(d, *, create=True):
        if create and when():
            raise OSError("synthetic: read-only store directory")
        return real(d, create=create)
    monkeypatch.setattr(m, "_ensure_safe_dir", guarded)


def _stopped(svc):
    """Start the drain on a loop, then stop (= seal) it; returns the stop report."""
    async def go():
        svc.start_incident_delivery()
        return await svc.stop_incident_delivery()
    return run(go())


# ================================================================ D. Risk 4: the bounded hand-over

def test_b11_risk4_a_worker_burst_of_500_raises_is_bounded_and_coalesced(tmp_path, caplog):
    import threading

    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "held", key="ibkr-post-probe-held")        # the episode exists

    def burst():
        for i in range(500):                          # identical reminder raises + 500 distinct pages
            svc.alert("critical", _FTITLE, "held", key="ibkr-post-probe-held")
            svc.alert("critical", _FTITLE, f"page {i}", key=f"probe-stop:sa-probe-{i:012d}")
    th = threading.Thread(target=burst)
    with caplog.at_level("DEBUG"):
        th.start()
        th.join()
    # B12 lead R-N1 item 5 / R-N2: the worker only put_nowait()s into ONE bounded queue: no I/O,
    # no log, no state; every entry over the bound is a REFUSED(FULL) counter
    assert not [r for r in caplog.records if r.thread == th.ident], [r.getMessage() for r in caplog.records]
    assert len(inc.items) == 1 and inc._q.qsize() == inc.cap - 1 <= m.MAX_ITEMS
    assert inc.refused[m.DEGRADED_FULL] == 1000 - (inc.cap - 1)
    inc._ingest()                                                           # owner thread
    assert inc._q.qsize() == 0 and m.DEGRADED_FULL in inc.causes            # capacity, visibly
    assert len(inc.items) <= m.MAX_ITEMS
    assert inc._report(final_save=None, abandoned=False)["refused"][m.DEGRADED_FULL] == 1000 - (inc.cap - 1)


def test_b11_risk4_the_owed_notice_never_uses_the_ordinary_admission(tmp_path):
    """B12 lead R-N1 items 3 / 5: there is no incident mutex any more, and an owed notice never
    enters the ordinary path: it sits in its fixed incident slot."""
    from stock_agent.incident_delivery import DEGRADED_FULL, DEGRADED_FULL_TEXT, DEGRADED_WRITE
    from tests.test_ibkr_b7 import _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))
    inc = svc.incidents
    inc.cap = 1
    used = []
    svc.admit_notice_without_eviction = lambda *a, **k: used.append(a)
    svc.alert("critical", _FTITLE, "first", key="probe-stop:sa-probe-000000000001")
    assert not svc.alert("critical", _FTITLE, "second", key="probe-stop:sa-probe-000000000002")
    inc._cause_on(DEGRADED_WRITE)
    assert DEGRADED_FULL in inc.causes and used == [] and svc.outbox == []
    assert inc._notices[DEGRADED_FULL].event.body == DEGRADED_FULL_TEXT and DEGRADED_WRITE in inc._notices
    assert not hasattr(inc, "_lock") and not hasattr(inc, "_run_deferred")


@pytest.mark.parametrize("bad", ["schema", "bytes"])
def test_b11_risk4_a_store_rule_refusal_has_its_own_sticky_cause_never_full(tmp_path, monkeypatch, bad):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))
    inc = svc.incidents
    if bad == "schema":
        monkeypatch.setattr(inc, "_item_from", lambda *a, **k: (_ for _ in ()).throw(m._Unsafe("x")))
    else:
        monkeypatch.setattr(m, "MAX_FILE_BYTES", m.SINK_RESERVE_BYTES + 10)
    r = svc.alert("critical", _FTITLE, "body", key=_FKEY)
    assert r is m.Admission.REFUSED
    assert m.DEGRADED_REFUSED in inc.causes and m.DEGRADED_FULL not in inc.causes
    assert inc._notices[m.DEGRADED_REFUSED].event.body == m.DEGRADED_REFUSED_TEXT      # owed (B12 slot)
    inc._cause_off(m.DEGRADED_REFUSED)
    assert m.DEGRADED_REFUSED in inc.causes                                 # sticky


def test_b11_risk4_a_check_fields_refusal_is_refused_not_full(tmp_path, monkeypatch):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))

    def boom(*a, **k):
        raise m._Unsafe("synthetic")
    monkeypatch.setattr(m, "check_fields", boom)
    assert svc.alert("critical", _FTITLE, "body", key=_FKEY) is m.Admission.REFUSED
    assert m.DEGRADED_REFUSED in svc.incidents.causes and m.DEGRADED_FULL not in svc.incidents.causes


# ================================================================ E. Risk 5: the owed notice is durable

def test_b11_risk5_an_owed_full_notice_survives_process_turnover(tmp_path):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FTITLE, _persist, _Sink
    svc = _own(tmp_path, _Sink([False]))
    inc = svc.incidents
    inc.cap = 1

    svc.alert("critical", _FTITLE, "first", key="probe-stop:sa-probe-000000000001")
    assert not svc.alert("critical", _FTITLE, "second", key="probe-stop:sa-probe-000000000002")
    assert m.DEGRADED_FULL in inc._notices
    run(inc.drain())                                                        # not acked: still owed
    assert m.DEGRADED_FULL in inc._notices
    _persist(svc)
    assert _raw(tmp_path)["notices"] == [m.DEGRADED_FULL]                   # owed, on disk
    # the process dies; the next one owes the SAME notice and delivers it once, on the incident
    # path only (B12 lead R-N1 item 3), retired only by an exactly-True ack
    d2 = _Sink([True])
    again = _own(tmp_path, d2)                                              # the load (in the claim)
    assert m.DEGRADED_FULL in again.incidents._notices
    run(again.incidents.drain())
    run(again.incidents.drain())
    assert d2.calls.count(m.DEGRADED_FULL_TEXT) == 1 and not again.incidents._notices   # once
    assert not [e for e in again.outbox if e.event.body == m.DEGRADED_FULL_TEXT]
    _persist(again)
    assert _raw(tmp_path)["notices"] == []                                  # no longer owed
    third = _own(tmp_path, _Sink([False]))
    assert m.DEGRADED_FULL not in third.incidents._notices                  # never doubled


def test_b11_risk5_a_store_with_an_unknown_notice_is_rejected(tmp_path):
    from tests.test_ibkr_b7 import _doc, _write_store
    import stock_agent.incident_delivery as m
    doc = json.loads(_doc([]))
    doc["notices"] = ["not a cause"]
    _write_store(_store_path(tmp_path), json.dumps(doc))
    svc = _own(tmp_path)
    svc.incidents.items
    assert m.DEGRADED_STORE in svc.incidents.causes


# ================================================================ F. Risk 6 / R-G4 / R-G5: the seal

def test_b11_rg4_the_seal_fences_every_stale_save_and_send(tmp_path):
    import asyncio
    import os

    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    sink = _Sink([False])
    svc = _own(tmp_path, sink)
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "kept page", key=_FKEY)

    async def go():
        svc.start_incident_delivery()
        rep = await svc.stop_incident_delivery()
        before = (_store_path(tmp_path).read_bytes(), os.stat(_store_path(tmp_path)).st_mtime_ns)
        calls = len(sink.calls)
        # a stale finally / orphan on the loop after the seal: every write path is fenced
        inc._dirty = True
        assert inc._save() is False
        inc._save_if_dirty()
        inc._on_handover()                                                  # B12: a stale wake-up
        inc._ingest()
        assert await inc.drain() == 0 and await inc.drain_scoped() == 0
        inc.start()
        assert inc._task is None and inc.sealed
        await asyncio.sleep(0)
        after = (_store_path(tmp_path).read_bytes(), os.stat(_store_path(tmp_path)).st_mtime_ns)
        return rep, before, after, calls
    rep, before, after, calls = run(go())
    assert rep["sealed"] is True and rep["final_save"] is True and rep["pending"] == 1
    assert before == after and len(sink.calls) == calls                     # bytes + mtime unchanged
    assert [d["body"] for d in _raw(tmp_path)["items"]] == ["kept page"]
    assert m.DEGRADED_STOPPED not in inc.causes                              # nothing was refused yet


def test_b11_rg4_worker_pages_before_the_seal_are_saved_and_after_it_refused_and_counted(tmp_path, caplog, capsys,
                                                                                         monkeypatch):
    import threading
    import weakref

    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))
    inc = svc.incidents
    res = {}

    async def go():
        svc.start_incident_delivery()
        th = threading.Thread(target=lambda: res.__setitem__("before", svc.alert(
            "critical", _FTITLE, "worker before", key="probe-stop:sa-probe-000000000001")))
        th.start()
        th.join()
        return await svc.stop_incident_delivery()
    rep = run(go())
    assert res["before"] and rep["pending"] == 1 and rep["not_durable"] == 0
    assert [d["body"] for d in _raw(tmp_path)["items"]] == ["worker before"]
    before = _store_path(tmp_path).read_bytes()
    with caplog.at_level("DEBUG"):
        th = threading.Thread(target=lambda: res.__setitem__("after", svc.alert(
            "critical", _FTITLE, "worker after", key="probe-stop:sa-probe-000000000002")))
        th.start()
        th.join()
    assert res["after"] is m.Admission.REFUSED and not res["after"]
    # B12 lead R-N2: the worker does NO I/O: a counter only (never a log line from the worker,
    # never a state change); visible on the ONE fixed exit line (a hard kill prints nothing)
    assert inc.refused[m.DEGRADED_STOPPED] == 1 and inc._silent == 1
    assert not [r for r in caplog.records if r.thread == th.ident]
    assert _store_path(tmp_path).read_bytes() == before and inc._q.qsize() == 0
    monkeypatch.setattr(m, "_INSTANCES", weakref.WeakSet([inc]))
    capsys.readouterr()
    m._exit_line()
    err = capsys.readouterr().err
    assert err == m.EXIT_LINE.format(n=1) + "\n", err
    assert "delivered" not in err.replace("not delivered", "") and "worker after" not in err


@pytest.mark.parametrize("key,title", [("all-writes-held", "IBKR: every write held"),
                                       ("post-probe-held", "IBKR: writes held after the probe")])
def test_b11_rg4_a_local_only_receipt_refused_under_stopped_keeps_the_pinned_sentence(tmp_path, caplog, key, title):
    import logging

    import stock_agent.incident_delivery as m
    from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
    from tests.test_ibkr_b7 import _sched, _session, _Sink
    svc = _own(tmp_path, _Sink([False]))
    _stopped(svc)
    ss = _session(_sched(svc))
    secret = "DU0000001"
    ss.settings.account = secret
    with caplog.at_level(logging.DEBUG):
        ss._say("critical", title, f"held for {secret}", key)
    recs = [r for r in caplog.records if r.levelno >= logging.ERROR]
    # the FROZEN session logs the scrubbed body first, then calls its hook (which refuses)
    first = next(i for i, r in enumerate(recs) if "held for" in r.getMessage())
    refusal = next(i for i, r in enumerate(recs) if "refused" in r.getMessage())
    assert first < refusal and recs[first].levelno == logging.CRITICAL
    assert recs[refusal].levelno == logging.CRITICAL and LATCH_UNVERIFIED_TEXT in recs[refusal].getMessage()
    assert all(secret not in r.getMessage() for r in caplog.records)
    assert svc.incidents.refused[m.DEGRADED_STOPPED] == 1


def test_b11_rg4_an_ordinary_family_key_refused_under_stopped_is_an_error_not_the_latch_sentence(tmp_path, caplog):
    import logging

    from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))
    _stopped(svc)
    with caplog.at_level(logging.DEBUG):
        assert not svc.alert("critical", _FTITLE, "late", key=_FKEY)
    rec = [r for r in caplog.records if "refused" in r.getMessage()]
    assert rec and rec[0].levelno == logging.ERROR and LATCH_UNVERIFIED_TEXT not in rec[0].getMessage()


def test_b11_rg4_a_failed_final_save_is_reported_and_a_restart_keeps_the_last_good_store(tmp_path, monkeypatch,
                                                                                          caplog):
    from tests.test_ibkr_b7 import _FTITLE, _persist, _Sink
    svc = _own(tmp_path, _Sink([False]))
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "durable page", key="probe-stop:sa-probe-000000000001")
    _persist(svc)
    svc.alert("critical", _FTITLE, "memory page", key="probe-stop:sa-probe-000000000002")
    _unwritable(monkeypatch)                           # from here every save fails (final one too)
    with caplog.at_level("ERROR"):
        rep = _stopped(svc)
    assert rep["final_save"] is False and rep["not_durable"] == 1 and rep["sealed"] is True
    assert any("final save FAILED" in r.getMessage() for r in caplog.records)
    again = _own(tmp_path, _Sink([True]))
    assert [it.event.body for it in again.incidents.items] == ["durable page"]   # the last good store


def test_b11_rg4_killed_before_the_final_save_then_a_restart_reloads_items_and_markers(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink, _Tg
    mono = _Mono()

    class _Hang(_Sink):
        async def send_payload_once(self, *a, **k):
            import asyncio
            self.calls.append("hang")
            await asyncio.sleep(30)
    d = _Hang([False])
    svc = _own(tmp_path, d, _Tg([False]), mono=mono)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    run(svc.incidents.drain())                         # Discord unresolved (sink timeout)
    assert "discord:risk" in svc.incidents._report(final_save=None, abandoned=False)["unresolved"]
    # the process is killed here (no stop): the marker saved before the send is on disk
    entry = _raw(tmp_path)["sinks"]["discord:risk"]
    assert entry["wait_s"] == 300.0
    mono.t += 10
    again = _own(tmp_path, _Sink([True]), _Tg([True]), mono=mono)
    assert [it.event.body for it in again.incidents.items] == ["page"]
    assert again.incidents._sinks_state["discord:risk"].rate_at == pytest.approx(mono.t + 290, abs=0.01)


@pytest.mark.parametrize("boot", ["same", "reboot", "unknown"])
def test_b11_rg5_a_reloaded_marker_gates_only_its_destination(tmp_path, boot):
    import asyncio

    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink, _Tg
    mono = _Mono()

    class _Hang(_Sink):
        async def send_payload_once(self, *a, **k):
            self.calls.append("hang")
            await asyncio.sleep(30)
    tg = _Tg([False])
    svc = _own(tmp_path, _Hang([False]), tg, mono=mono)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    run(svc.incidents.drain())
    raw = _raw(tmp_path)["sinks"]
    assert set(raw) == {"discord:risk", "telegram"} or set(raw) == {"discord:risk"}
    mono.t += 100
    d2, tg2 = _Sink([True]), _Tg([True])
    new_boot = {"same": _BOOT, "reboot": "b0000000-0000-0000-0000-000000000002", "unknown": None}[boot]
    again = _own(tmp_path, d2, tg2, mono=mono, boot=new_boot)
    again.incidents.items
    gate = again.incidents._sinks_state["discord:risk"].rate_at
    want = mono.t + (200 if boot == "same" else 300)
    assert gate == pytest.approx(want, abs=0.01)                       # remainder / full, never early
    run(again.incidents.drain())
    assert d2.calls == []                                               # Discord waits
    if "telegram" not in raw:                                           # Telegram was resolved: not gated
        assert again.incidents._sinks_state.get("telegram") is None or \
            again.incidents._sinks_state["telegram"].rate_at is None
    mono.t = want + 0.01
    run(again.incidents.drain())
    assert d2.calls == ["page"]


def test_b11_rg5_a_resolved_send_drops_its_marker_in_the_successful_save(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    mono = _Mono()
    svc = _own(tmp_path, _Sink([False]), mono=mono)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    seen = []
    real = svc.incidents._sink_docs
    sink = svc.discord

    def spy():
        out = real()
        seen.append((len(sink.calls), dict(out)))
        return out
    svc.incidents._sink_docs = spy
    run(svc.incidents.drain())
    before = [docs for calls, docs in seen if calls == 0]
    assert any(x.get("discord:risk", {}).get("wait_s") == 300.0 for x in before), seen   # BEFORE the send
    assert "discord:risk" not in _raw(tmp_path)["sinks"]                       # outcome durable: dropped
    assert svc.incidents._sinks_state["discord:risk"].marker is None


def test_b11_rg5_a_durable_long_retry_after_supersedes_the_provisional_hold(tmp_path):
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Out
    mono = _Mono()
    svc = _own(tmp_path, _Out(ok=False, status_code=429, retry_after_sec=3600.0, error="x"), mono=mono)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    run(svc.incidents.drain())
    entry = _raw(tmp_path)["sinks"]["discord:risk"]
    assert entry["wait_s"] == 3600.0                                    # never the 300 s marker
    mono.t += 10
    again = _own(tmp_path, mono=mono)
    again.incidents.items
    assert again.incidents._sinks_state["discord:risk"].rate_at == pytest.approx(mono.t + 3590, abs=0.01)


def test_b11_rg5_the_marker_merge_never_shortens_a_known_floor():
    from stock_agent.incident_delivery import _merge_entries
    floor = {"boot_id": _BOOT, "mono_deadline_ns": 5_000 * 10 ** 9, "wait_s": 3600.0,
             "not_before_at": "2026-12-04T16:00:00+00:00"}
    marker = {"boot_id": _BOOT, "mono_deadline_ns": 1_300 * 10 ** 9, "wait_s": 300.0,
              "not_before_at": "2026-12-04T15:05:00+00:00"}
    for pair in ([floor, marker], [marker, floor]):
        got = _merge_entries(pair)
        assert got["mono_deadline_ns"] == floor["mono_deadline_ns"] and got["wait_s"] == 3600.0


def test_b11_rg5_under_write_a_known_floor_is_not_shortened_and_the_send_is_reported(tmp_path, monkeypatch, caplog):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Out
    mono = _Mono()
    sink = _Out(ok=False, status_code=429, retry_after_sec=3600.0, error="x")
    svc = _own(tmp_path, sink, mono=mono)
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    inc.items
    _unwritable(monkeypatch)                                            # the store is not writable
    with caplog.at_level("ERROR"):
        run(inc.drain())
    # B12 lead R-N1 item 3: the owed WRITE notice travels on this path, ahead of the page (the
    # pinned notice-first order); it takes the 429 and the floor then gates the page too (R-N4)
    assert sink.calls == [m.DEGRADED_WRITE_TEXT]                        # WRITE still sends from memory
    assert [it.event.body for it in inc.items] == ["page"]
    assert inc._sinks_state["discord:risk"].rate_at == pytest.approx(mono.t + 3600, abs=0.01)
    assert inc._sink_docs()["discord:risk"]["wait_s"] == 3600.0         # never the 300 s hold
    assert "discord:risk" in inc.marker_unsaved
    assert any("not recorded durably" in r.getMessage() for r in caplog.records)
    run(inc.drain())
    assert sink.calls == [m.DEGRADED_WRITE_TEXT]                        # the floor holds in memory
    rep = _stopped(svc)
    assert rep["not_recorded_durably"] == ["discord:risk"] and rep["final_save"] is False
    assert m.DEGRADED_WRITE in inc.causes


def test_b11_rg5_an_unsaved_marker_is_named_in_the_stop_report_and_the_log(tmp_path, monkeypatch, caplog):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([True]))
    inc = svc.incidents
    svc.alert("critical", _FTITLE, "page", key=_FKEY)
    inc.items
    sink = svc.discord
    _unwritable(monkeypatch, when=lambda: "page" not in sink.calls)     # only the marker save fails
    run(inc.drain())
    # B12 lead R-N1 item 3: the owed WRITE notice (this path, first) then the page
    assert sink.calls[-1] == "page" and "discord:risk" in inc.marker_unsaved
    assert sink.calls[:-1] in ([], [m.DEGRADED_WRITE_TEXT])
    with caplog.at_level("ERROR"):
        rep = _stopped(svc)
    assert rep["not_recorded_durably"] == ["discord:risk"] and rep["final_save"] is True
    assert any("not recorded durably ['discord:risk']" in r.getMessage() for r in caplog.records)


def test_b11_rg4_a_stop_that_times_out_reports_an_honest_outcome(tmp_path, caplog):
    import asyncio

    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink

    class _Stubborn(_Sink):
        async def send_payload_once(self, *a, **k):
            self.calls.append("x")
            while True:
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    continue
    sink = _Stubborn([False])
    svc = _own(tmp_path, sink)
    svc.alert("critical", _FTITLE, "page", key=_FKEY)

    async def go():
        svc.start_incident_delivery()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if sink.calls:
                break
        return await svc.stop_incident_delivery()
    loop = asyncio.new_event_loop()
    try:
        with caplog.at_level("ERROR"):
            rep = loop.run_until_complete(go())
    finally:
        for t in asyncio.all_tasks(loop):
            t.cancel()
        loop.close()
    assert rep["sealed"] is True and rep["final_save"] is True and rep["pending"] == 1
    assert rep["unresolved"] == ["discord:risk"]                       # never reported as resolved
    assert any("sealed" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)
    assert _raw(tmp_path)["sinks"]["discord:risk"]["wait_s"] == m.UNRESOLVED_HOLD_S


# ================================================================ G. R-G2 / R-G3: the single owner

def test_b11_rg3_the_owner_is_claimed_at_exactly_two_sites():
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1] / "stock_agent"
    hits = sorted((str(p.relative_to(root)), len(re.findall(r"claim_incident_owner|\.claim_owner\(", p.read_text())))
                  for p in root.rglob("*.py")
                  if re.search(r"claim_incident_owner|\.claim_owner\(", p.read_text())
                  and p.name not in ("alerts.py",))
    assert hits == [("ibkr_operator.py", 1), ("scheduler.py", 1)], hits
    alerts = (root / "alerts.py").read_text()
    assert alerts.count(".claim_owner()") == 1 and "def claim_incident_owner" in alerts


def test_b11_rg3_a_non_owner_never_opens_the_store_or_sends(tmp_path, monkeypatch):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _doc, _good_item, _Sink, _write_store
    _write_store(_store_path(tmp_path), _doc([_good_item()]))
    before = _store_path(tmp_path).read_bytes()
    opened = []
    real = m.IncidentDelivery._read_disk
    monkeypatch.setattr(m.IncidentDelivery, "_read_disk", lambda self: opened.append(1) or real(self))
    sink = _Sink([True])
    svc = _non_owner(tmp_path, sink)
    inc = svc.incidents
    assert inc.is_owner is False and inc.items == []
    assert svc.alert("critical", _FTITLE, "page", key=_FKEY) is m.Admission.REFUSED
    run(inc.drain())
    run(inc.drain_scoped())

    async def go():
        inc.start()
        return await inc.stop()
    rep = run(go())
    assert opened == [] and sink.calls == [] and _store_path(tmp_path).read_bytes() == before
    assert rep["owner"] is False and rep["refused"] == {m.DEGRADED_NOT_OWNER: 1}
    assert m.DEGRADED_NOT_OWNER in inc.causes and inc._task is None


@pytest.fixture
def op_env(tmp_path, monkeypatch):
    """The operator test module's own autouse setup (gateway marker + production defaults)."""
    from tests import test_ibkr_operator as t
    from tests.test_ibkr_equity import _MARKER, write_marker
    t._production_defaults(monkeypatch)
    _MARKER["path"] = write_marker(tmp_path)
    yield t.Env(tmp_path)
    _MARKER.clear()


class _OpAlerts:
    """The operator's alert surface with a REAL incident path (non-owner until claimed)."""

    def __init__(self, svc):
        self.svc = svc
        self.outbox = svc.outbox
        self.claimed = 0

    def alert(self, *a, **k):
        return self.svc.alert(*a, **k)

    async def flush(self, **k):
        return 0

    def claim_incident_owner(self):
        self.claimed += 1
        self.svc.claim_incident_owner()

    @property
    def incidents(self):
        return self.svc.incidents


def test_b11_rg3_an_offline_verb_reports_not_owner_on_stderr_and_exits_5(tmp_path, op_env, capsys):
    from stock_agent import ibkr_operator as op
    env = op_env
    svc = _non_owner(tmp_path)
    env.alerts = _OpAlerts(svc)

    def factory(config):
        c = env.factory(config)

        async def act(**_k):
            svc.alert("critical", *_HELD[::-1], key=_HELD[0])       # a family page from this verb
            return {"revoked": True}
        c.entry_stage_action = act
        assert c.session.alert is None or not callable(getattr(c.session, "alert", None)) or True
        return c
    code, body = env("--by", "operator", "revoke-probe", factory=factory)
    ib, c = env.clients[-1]
    assert env.alerts.claimed == 0 and getattr(c.session, "alert", None) is None    # T1: no hook
    assert code == op.EXIT_NOTIFY_FAILED, body
    assert "NOT_OWNER" in body["incident_pages"] and "not delivered" in body["incident_pages"]
    assert "NOT_OWNER" in capsys.readouterr().err
    assert not _store_path(tmp_path).exists()


def test_b11_rg3_a_connecting_verb_claims_drains_and_seals(tmp_path, op_env):
    from tests.test_ibkr_b7 import _Sink
    env = op_env
    sink = _Sink([True])
    svc = _non_owner(tmp_path, sink)
    env.alerts = _OpAlerts(svc)

    def factory(config):
        c = env.factory(config)

        async def act(**_k):
            c.session.alert("critical", "IBKR: write interlock", "interlock page", "ibkr:write-interlock")
            raise RuntimeError("synthetic refusal after the page")
        c.entry_stage_action = act
        return c
    code, body = env("--by", "operator", "clear-rollback", factory=factory)
    assert env.alerts.claimed == 1 and svc.incidents.sealed and code == 1
    assert sink.calls == ["interlock page"] and body["incident_delivery"]["final_save"] is True
    assert "incident_pages" not in body


def test_b11_rg3_a_failed_final_save_under_a_connecting_verb_exits_5(tmp_path, op_env, monkeypatch, capsys):
    from stock_agent import ibkr_operator as op
    from tests.test_ibkr_b7 import _Sink
    env = op_env
    svc = _non_owner(tmp_path, _Sink([False]))
    env.alerts = _OpAlerts(svc)
    monkeypatch.setattr(op, "_act", _ok_act)
    _unwritable(monkeypatch, when=lambda: svc.incidents._final_saving)
    code, body = env("--by", "operator", "clear-rollback")
    assert body["incident_delivery"]["final_save"] is False
    assert "final incident store save FAILED" in body["incident_pages"]
    assert code == op.EXIT_NOTIFY_FAILED and "FAILED" in capsys.readouterr().err


async def _ok_act(client, args, by, account, say):
    say("critical", "IBKR: write interlock", "interlock page", "ibkr:write-interlock")
    return 0, {"ok": True}


@pytest.mark.parametrize("verb", ["clear-rollback", "set-stage", "revoke-probe"])
def test_b11_rg3_a_busy_agent_lock_refuses_before_any_client_hook_or_store(tmp_path, op_env, verb):
    import fcntl

    from stock_agent import ibkr_operator as op
    env = op_env
    argv = ("--by", "operator", verb) + (("1",) if verb == "set-stage" else ())
    with (tmp_path / op.LOCK_FILE).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, body = env(*argv)
    assert code == 3 and "lock is held" in body["error"]
    assert env.clients == [] and env.alert_factories == 0 and not _store_path(tmp_path).exists()


def test_b11_rg3_an_unknown_verb_is_refused_with_rc_2(tmp_path, op_env):
    import argparse

    from stock_agent import ibkr_operator as op
    env = op_env
    made = []
    out = __import__("io").StringIO()
    code = op._locked(argparse.Namespace(action="not-a-verb"), "operator", env.config, env.factory,
                      lambda c: made.append(c), out)
    assert code == 2 and "unknown operator verb" in out.getvalue(), out.getvalue()
    assert made == []                                                   # no alerts, no hook, no store


# ================================================================ H. hold-all-writes per-event receipt

class _RecDiscord:
    def __init__(self, token, channels, ok, opt=""):
        self.token, self.channels, self.ok, self.opt = token, channels, ok, opt
        self.calls, self.closed = [], 0

    def options_channel(self, _k):
        return self.opt

    def build_critical_mention(self, _t):
        return None, {"parse": []}

    async def send_payload_once(self, ch, **_k):
        from stock_agent.discord_alerts import SendOutcome
        self.calls.append(ch)
        if self.ok == "halt":
            return SendOutcome(ok=False, status_code=401, auth_error=True, error="x")
        return SendOutcome(ok=self.ok is True, status_code=200 if self.ok is True else 500, error="x")

    async def close(self):
        self.closed += 1


class _RecTg:
    def __init__(self, enabled, result):
        self.enabled, self.result, self.calls, self.closed = enabled, result, [], 0

    async def send_message(self, html):
        self.calls.append(html)
        return self.result

    async def close(self):
        self.closed += 1


def _ordinary_svc(tmp_path, d, tg):
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    from tests.test_ibkr_b7 import _Clock
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    return AlertService(cfg, discord=d, telegram=tg, outbox_path=tmp_path / "outbox.json", clock=_Clock())


_CHANNELS = [{}, {"risk": "1"}, {"announcements": "2"}, {"risk": "1", "daily_pnl": "3"}]


@pytest.mark.parametrize("token", ["", "t"])
@pytest.mark.parametrize("ci", range(len(_CHANNELS)))
@pytest.mark.parametrize("tg_on", [False, True])
@pytest.mark.parametrize("opt", ["", "9"])
def test_b11_t5_the_operators_intended_sinks_equal_the_ordinary_flush(tmp_path, token, ci, tg_on, opt):
    """Config matrix: the receipt's intended-sink computation is exactly what flush attempts."""
    from stock_agent import ibkr_operator as op
    n = 0
    for sev in ("critical", "warning"):
        for ck in ("risk", "announcements", "daily_summary", "options:x", "other"):
            for mirror in (None, True, False):
                n += 1
                d, tg = _RecDiscord(token, dict(_CHANNELS[ci]), True, opt), _RecTg(tg_on, True)
                sub = tmp_path / f"c{n}"
                sub.mkdir(mode=0o700)
                svc = _ordinary_svc(sub, d, tg)
                svc.alert(sev, "IBKR operator action", "line", key=f"ibkr-operator:hold-all-writes:{n}",
                          channel_key=ck, mirror_telegram=mirror)
                [item] = list(svc.outbox)
                want = op.ordinary_intended_sinks(svc, item.event)
                run(svc.flush())
                assert want == (bool(d.calls), bool(tg.calls)), (sev, ck, mirror, want, d.calls, tg.calls)


@pytest.mark.parametrize("d_ok,tg_res,overall", [
    (True, True, "delivered"), (True, False, "partial"), (False, True, "partial"),
    (False, None, "unverified"), ("halt", True, "partial"), ("halt", False, "unverified"),
    (None, True, "delivered"), (None, "on-off", "unverified"), (True, 1, "partial"), (None, 1, "unverified")])
def test_b11_t5_the_hold_receipt_matrix(tmp_path, d_ok, tg_res, overall):
    from stock_agent import ibkr_operator as op
    token = "" if d_ok is None else "t"
    d = _RecDiscord(token, {"risk": "1"}, d_ok)
    tg = _RecTg(tg_res != "on-off" or False, tg_res) if tg_res != "on-off" else _RecTg(False, True)
    if d_ok is None and tg_res == "on-off":
        d.token = ""
    svc = _ordinary_svc(tmp_path, d, tg)
    svc.alert("critical", "IBKR operator action", "line", key="ibkr-operator:hold-all-writes:1", mirror_telegram=True)
    [item] = list(svc.outbox)
    raw = op.record_raw(svc)                     # B12 lead R-N1 item 7: the operator-scoped recorder
    run(svc.flush())
    got = op.hold_receipt(svc, item, raw)
    assert got["overall"] == overall, got
    assert op.hold_receipt(svc, item)["overall"] == "unverified"         # no raw recorded: never delivered
    if overall == "partial":
        assert "not delivered" in (got["discord"], got["telegram"])     # the missing sink is named
    assert op.hold_receipt(svc, None)["overall"] == "unverified"
    if overall == "delivered" and d_ok is True:
        item.telegram_done = 1                                          # exactly True only
        assert op.hold_receipt(svc, item, raw)["telegram"] == "not delivered"
        assert op.hold_receipt(svc, item, raw)["overall"] == "partial"


def test_b11_t5_hold_all_writes_reports_per_event_and_closes_the_http_clients(tmp_path):
    import fcntl
    import io

    from stock_agent import ibkr_operator as op
    from tests.test_ibkr_hold_all_writes import _seed

    class Cfg:
        DATA_DIR = str(tmp_path)
        BROKER = "ibkr"
    _seed(tmp_path / "ibkr_orders.sqlite3.write-interlock")
    (tmp_path / "agent.lock").write_text("")
    d, tg = _RecDiscord("t", {"risk": "1"}, False), _RecTg(True, True)
    sub = tmp_path / "alerts"
    sub.mkdir(mode=0o700)
    svc = _ordinary_svc(sub, d, tg)
    with open(tmp_path / "agent.lock") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)                 # the bot is running
        out = io.StringIO()
        code = op.main(["--by", "operator", "hold-all-writes", "--reason", "pause"], config=Cfg(),
                       alert_factory=lambda c: svc, out=out)
    got = json.loads(out.getvalue())
    assert code == 0 and got["result"]["verified"]                      # the exit = the durable hold
    assert got["alerted"] is False and got["alert_delivery"]["overall"] == "partial"
    assert got["alert_delivery"]["discord"] == "not delivered" and got["alert_delivery"]["telegram"] == "delivered"
    assert got["alert_delivery"]["note"] == op.HOLD_ALERT_UNVERIFIED
    assert d.closed == 1 and tg.closed == 1


# Test note (a): pinned at the B11 parent 9a924f157230c67f71e9d6304003dee4e4601cb4, so this runs
# (never skips) from an archive with no repository: sha256 over every module/class-level function
# of stock_agent/alerts.py except the two incident-owner entry points, NUL-joined as "name, newline,
# source" in sorted name order, with the one approved S3 insertion removed from AlertService.alert.
_ORDINARY_ALERTS_DIGEST = "f400700be18a2428d41ec6ce58843eaabd77a0916fc40c6075acb15534bac559"
_ORDINARY_ALERTS_FUNCS = 86            # functions at the parent (claim_incident_owner is new in B11)


def test_b11_t5_the_ordinary_alert_functions_are_byte_identical_to_the_parent():
    import ast
    import hashlib
    import pathlib
    root = pathlib.Path(__file__).parents[1]
    src = (root / "stock_agent" / "alerts.py").read_text()
    tree, lines = ast.parse(src), src.splitlines()
    new = {f"{c.name}.{f.name}" if c is not None else f.name: "\n".join(lines[f.lineno - 1:f.end_lineno])
           for c in [None, *[n for n in tree.body if isinstance(n, ast.ClassDef)]]
           for f in (tree.body if c is None else c.body)
           if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
    added = ("            # security S3 (B11): account ids redacted and the key sanitised BEFORE any log\n"
             "            dedup_key = incident_safe_key(dedup_key)\n")
    assert new["AlertService.alert"].count(added) == 1                   # only inside the incident branch
    assert new["AlertService.alert"].index(added) > new["AlertService.alert"].index("is_incident_page_key(dedup_key)")
    new["AlertService.alert"] = new["AlertService.alert"].replace(added, "")
    assert "AlertService.claim_incident_owner" in new and "AlertService.stop_incident_delivery" in new
    keep = {k: v for k, v in new.items()
            if k not in ("AlertService.claim_incident_owner", "AlertService.stop_incident_delivery")}
    assert len(keep) == _ORDINARY_ALERTS_FUNCS - 1, sorted(keep)
    got = hashlib.sha256("\0".join(f"{k}\n{keep[k]}" for k in sorted(keep)).encode()).hexdigest()
    assert got == _ORDINARY_ALERTS_DIGEST


# ================================================================ I. Security S1 / S2 / S3

@pytest.mark.parametrize("ch", ["\U0001f600", "\u2014", "a"])
def test_b11_s1_fit_text_holds_both_caps_and_round_trips(tmp_path, ch):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _persist, _Sink
    for n in (m.MAX_PERSISTED_TEXT - 1, m.MAX_PERSISTED_TEXT, m.MAX_PERSISTED_TEXT + 1, 3000):
        s = m.fit_text(ch * n, m.MAX_PERSISTED_TEXT, m.MAX_BODY_BYTES)
        assert len(s) <= m.MAX_PERSISTED_TEXT and m.json_bytes(s) <= m.MAX_BODY_BYTES
    svc = _own(tmp_path, _Sink([False]))
    for i, n in enumerate((m.MAX_PERSISTED_TEXT, 3000)):
        assert svc.alert("critical", "t", ch * n, key=f"probe-stop:sa-probe-{i:012d}")
    assert m.DEGRADED_FULL not in svc.incidents.causes and m.DEGRADED_REFUSED not in svc.incidents.causes
    _persist(svc)
    again = _own(tmp_path)
    assert [it.event.body for it in again.incidents.items] == [it.event.body for it in svc.incidents.items]


@pytest.mark.parametrize("ck", ["a" * 33, "b" * 64, "x" * 40])
def test_b11_s2_an_old_grammar_channel_key_takes_the_default_route_and_its_429_is_saved(tmp_path, ck):
    import stock_agent.incident_delivery as m
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Out
    assert not m.valid_channel_key(ck) and m.valid_channel_key("a" * 32)
    svc = _own(tmp_path, _Out(ok=False, status_code=429, retry_after_sec=600.0, error="x"), mono=_Mono())
    assert svc.alert("critical", _FTITLE, "page", key=_FKEY, channel_key=ck)
    [it] = svc.incidents.items
    assert it.route == "risk"
    run(svc.incidents.drain())
    assert _raw(tmp_path)["sinks"]["discord:risk"]["wait_s"] == 600.0     # never silently dropped


def test_b11_s3_an_account_like_id_and_a_newline_in_a_family_key_never_reach_a_log(tmp_path, caplog):
    import logging

    from tests.test_ibkr_b7 import _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))
    bad = "probe-stop:DU0000001\nINJECTED U0000001"
    with caplog.at_level(logging.DEBUG):
        svc.alert("critical", _FTITLE, "page", key=bad, resolved=True)
        svc.alert("critical", _FTITLE, "page", key=bad, fields=[("a", "b", False)])
        _stopped(svc)
        svc.alert("critical", _FTITLE, "page", key=bad)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "DU0000001" not in text and "U0000001" not in text and "\nINJECTED" not in text, text
    for it in svc.incidents.items:
        assert "DU0000001" not in (it.event.key or "") and "\n" not in (it.event.key or "")


# ================================================================ J. test 1: _restore_rate

@pytest.mark.parametrize("case", ["same_boot_passed", "same_boot_future", "reboot"])
def test_b11_test1_a_restored_rate_is_zero_the_remainder_or_the_full_wait(tmp_path, case):
    svc = _own(tmp_path, mono=_Mono(5000.0))
    inc = svc.incidents
    entry = {"boot_id": _BOOT if case != "reboot" else "b0000000-0000-0000-0000-00000000000f",
             "wait_s": 600.0, "not_before_at": "2026-12-04T15:10:00+00:00",
             "mono_deadline_ns": int((4900.0 if case == "same_boot_passed" else 5250.0) * 1e9)}
    _e, at = inc._restore_rate(entry, 5000.0)
    want = {"same_boot_passed": 5000.0, "same_boot_future": 5250.0, "reboot": 5600.0}[case]
    assert at == pytest.approx(want, abs=1e-6)
    assert at >= 5000.0                                                 # never early


def test_b11_test1_a_deadline_beyond_wait_plus_one_is_inconsistent_and_waits_in_full(tmp_path):
    svc = _own(tmp_path, mono=_Mono(5000.0))
    entry = {"boot_id": _BOOT, "wait_s": 60.0, "not_before_at": "2026-12-04T15:01:00+00:00",
             "mono_deadline_ns": int(5100.0 * 1e9)}                     # 100 s left of a 60 s wait
    _e, at = svc.incidents._restore_rate(entry, 5000.0)
    assert at == pytest.approx(5060.0)


# ================================================================ K. cancellation during the broker close

def _holder(svc, broker):
    import types

    from stock_agent.scheduler import StockAgentScheduler

    async def _alert(*a, **k):
        return None
    h = types.SimpleNamespace(
        alerts=svc, broker=broker, _job_tasks={}, _telemetry_task=None, _order_task=None,
        _options_task=None, engine=None, _state_ready=True, _pending_ledger_alerts=set(),
        store=types.SimpleNamespace(close=lambda: None), shutdown=lambda: None,
        _publish_runtime=lambda: None, _alert=_alert)
    h._cleanup_incident_delivery = types.MethodType(StockAgentScheduler._cleanup_incident_delivery, h)
    return h


def test_b11_k_a_cancellation_during_the_broker_close_still_stops_and_seals(tmp_path):
    import asyncio

    from stock_agent.scheduler import StockAgentScheduler
    from tests.test_ibkr_b7 import _FKEY, _FTITLE, _Sink
    svc = _own(tmp_path, _Sink([False]))

    class _Broker:
        async def aclose(self):
            svc.alert("critical", _FTITLE, "last page", key=_FKEY)
            raise asyncio.CancelledError

    async def go():
        svc.start_incident_delivery()
        await StockAgentScheduler._cleanup(_holder(svc, _Broker()))
    with pytest.raises(asyncio.CancelledError):
        run(go())
    assert svc.incidents.sealed and svc.incidents.stop_report["final_save"] is True
    assert [d["body"] for d in _raw(tmp_path)["items"]] == ["last page"]


def test_b11_k_a_late_worker_page_after_a_broker_close_timeout_is_refused_and_counted(tmp_path, caplog, capsys,
                                                                                     monkeypatch):
    import asyncio
    import logging
    import threading
    import weakref

    import stock_agent.incident_delivery as m
    from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
    from stock_agent.scheduler import StockAgentScheduler
    from tests.test_ibkr_b7 import _Sink
    svc = _own(tmp_path, _Sink([False]))
    go_on = threading.Event()
    res = {}

    def worker():
        go_on.wait(10)
        res["r"] = svc.alert("critical", _HELD[1], "held after close", key=_HELD[0])
    th = threading.Thread(target=worker)

    class _Broker:
        async def aclose(self):
            th.start()
            await asyncio.sleep(5)                     # the 1 s close bound expires

    async def go():
        svc.start_incident_delivery()
        await StockAgentScheduler._cleanup(_holder(svc, _Broker()))
    with caplog.at_level(logging.DEBUG):
        run(go())
        assert svc.incidents.sealed
        go_on.set()
        th.join(10)
    assert res["r"] is m.Admission.REFUSED and svc.incidents.refused[m.DEGRADED_STOPPED] == 1
    # B12 lead R-N2: the worker does no I/O (no log line from it); the ONE fixed exit line
    # carries the count and, for a local-only receipt key, the pinned latch sentence
    assert not [r for r in caplog.records if r.thread == th.ident]
    monkeypatch.setattr(m, "_INSTANCES", weakref.WeakSet([svc.incidents]))
    capsys.readouterr()
    m._exit_line()
    err = capsys.readouterr().err
    assert err == m.EXIT_LINE.format(n=1) + f" {LATCH_UNVERIFIED_TEXT}\n", err


# ================================================================ L. two-hour reminders

def _two_hours(svc, clock, d, tg, key="ibkr-probe-monitor-down"):
    from tests.test_ibkr_b7 import _flush, _FTITLE, _sched
    s = _sched(svc)
    for _ in range(720):                               # every 10 s for two hours
        run(s._alert("critical", _FTITLE, "monitor down", key=key))
        run(_flush(svc))
        clock.advance(10)


def test_b11_l_a_two_hour_full_down_keeps_one_owed_page_bounded_then_delivers_once(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _flush, _Sink, _Tg
    clock = _Clock()
    d, tg = _Sink([False]), _Tg([False])
    svc = _own(tmp_path, d, tg, clock)
    _two_hours(svc, clock, d, tg)
    assert len(svc.incidents.items) == 1                                # one owed page, never doubled
    for calls in (d.calls, tg.calls):
        assert 8 <= len(calls) <= 20, len(calls)                       # bounded backoff, never starved
    d.results, tg.results = [True], [True]
    nd, nt = len(d.calls), len(tg.calls)
    for _ in range(91):                                                 # within one 900 s backoff
        run(_flush(svc))
        clock.advance(10)
        if not svc.incidents.items:
            break
    assert svc.incidents.items == [] and len(d.calls) == nd + 1 and len(tg.calls) == nt + 1


def test_b11_l_a_two_hour_partial_down_never_resends_the_up_sink_and_bounds_the_down_one(tmp_path):
    from tests.test_ibkr_b7 import _Clock, _flush, _Sink, _Tg
    clock = _Clock()
    d, tg = _Sink([True]), _Tg([False])
    svc = _own(tmp_path, d, tg, clock)
    _two_hours(svc, clock, d, tg)
    assert len(svc.incidents.items) == 1 and svc.incidents.items[0].discord_done is True
    # the up sink: the first page, then reminders no sooner than critical_remind_sec, each
    # stating the raises it grouped (M4b episode model), never a per-tick re-send
    remind = int(svc.critical_remind_sec)
    assert d.calls[0] == "monitor down" and 1 <= len(d.calls) <= 1 + 7200 // remind, d.calls
    assert all("identical raises since the last page" in c for c in d.calls[1:])
    assert 8 <= len(tg.calls) <= 20, len(tg.calls)
    nd = len(d.calls)
    tg.results = [True]
    for _ in range(91):
        run(_flush(svc))
        clock.advance(10)
        if not svc.incidents.items:
            break
    assert svc.incidents.items == [] and len(d.calls) == nd           # the owed sink only
