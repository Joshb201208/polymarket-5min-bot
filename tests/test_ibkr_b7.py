"""B7 (risk / tester on B6 e090432). Synthetic data only (U0000001, round prices, 0000-padded ids).

- R1 / T1: the no-handoff proof reads no clock: a wall-clock step never flips it either way, a
  tampered timestamp is never promoted, and the witness and the BUY are the EXACT rows this
  process appended (the BUY first, in append order).
- R2 / T2: a durability lookup that raises (a property or ``__getattr__``) is unknown: one page.
- R3: no page body and no hold reason is ever blank.
- C: a variable input is filtered and bounded BEFORE the fixed template; every page-safe
  reason site has a non-empty controlled default.
- E: page_safe_text bounds its working text, redacts secrets and money before the cap cut,
  and the cut uses one whitespace definition.
- F: the page id filter (Security S-B6-2 shapes).
- R4 / T3: probe-stop / probe-hold / all-writes-hold pages end to end through the engine (or the
  session ``_say``), the real Scheduler alert path and AlertService with a fake sink.
"""

from __future__ import annotations

import json
import types
from datetime import datetime, timedelta, timezone

import pytest

from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_bootstrap_interlock import dress  # noqa: F401
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401


# ================================================================ R1 / T1 clock-free proof

def _shift(monkeypatch, delta: timedelta) -> None:
    """The wall clock the adapter sees (``client.datetime.now``) moved by ``delta``."""
    import stock_agent.ibkr.client as cl
    real = datetime

    class _Shifted(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + delta
    monkeypatch.setattr(cl, "datetime", _Shifted)


def _rows(c):
    hp = wil.handed_path(wil.interlock_path(c.orders))
    return hp, [json.loads(x) for x in hp.read_text().splitlines() if x.strip()]


def _put(hp, rows):
    hp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


def _restamp(c, which, at):
    hp, rows = _rows(c)
    for r in rows:
        if (which == "witness" and "stage" in r) or (
                which == "buy" and r.get("kind") == "order" and r.get("ref") == c._probe_ref):
            r["at"] = at
    _put(hp, rows)


def _iso(dt):
    return dt.isoformat()


def _witness_first(c):
    hp, rows = _rows(c)
    w = [r for r in rows if "stage" in r]
    _put(hp, w + [r for r in rows if "stage" not in r])


_R1 = {
    "witness_now_plus_1h": lambda c: _restamp(c, "witness", _iso(datetime.now(timezone.utc) + timedelta(hours=1))),
    "witness_now_plus_6min": lambda c: _restamp(c, "witness", _iso(datetime.now(timezone.utc) + timedelta(minutes=6))),
    "buy_now_plus_1h": lambda c: _restamp(c, "buy", _iso(datetime.now(timezone.utc) + timedelta(hours=1))),
    "witness_dated_2026_01_02": lambda c: _restamp(c, "witness", "2026-01-02T00:00:00+00:00"),
    "buy_dated_2026_01_02": lambda c: _restamp(c, "buy", "2026-01-02T00:00:00+00:00"),
    "witness_before_the_buy_in_the_journal": _witness_first,
    "no_in_memory_buy_row": lambda c: setattr(c, "_probe_buy_row", None),
    "no_in_memory_witness_row": lambda c: setattr(
        c, "_probe_stop_no_handoff", {k: v for k, v in c._probe_stop_no_handoff.items() if k != "row"}),
}


@pytest.mark.parametrize("how", ["lane", "sink"])
@pytest.mark.parametrize("step", [timedelta(hours=2), timedelta(minutes=2), timedelta(hours=-1)])
@pytest.mark.parametrize("tamper", sorted(_R1))
def test_b7_1_a_changed_row_is_never_promoted_by_any_clock_step(tmp_path, monkeypatch, how, step, tamper):
    from tests.test_ibkr_b3 import _adapter_c
    seen = {}

    def hook(c):
        _R1[tamper](c)
        seen["before"] = c.probe_stop_not_handed(c._probe_ref)
        _shift(monkeypatch, step)                    # the wall clock moves after the tamper
    out = _adapter_c(tmp_path, how, hook)
    assert seen["before"] is False and out["nh"] is False, (seen, out["journal"])


@pytest.mark.parametrize("how", ["lane", "sink"])
@pytest.mark.parametrize("step", [timedelta(hours=-1), timedelta(hours=2), timedelta(days=-400)])
def test_b7_1_control_the_genuine_proof_survives_any_wall_clock_step(tmp_path, monkeypatch, how, step):
    from tests.test_ibkr_b3 import _adapter_c
    seen = {}

    def hook(c):
        seen["before"] = c.probe_stop_not_handed(c._probe_ref)
        _shift(monkeypatch, step)
    out = _adapter_c(tmp_path, how, hook)
    assert seen["before"] is True and out["nh"] is True, (seen, out["journal"])


@pytest.mark.parametrize("tamper", [None, "buy_restamped", "buy_row_dropped_from_memory"])
def test_b7_1_real_sdk_the_fence_binds_the_probe_buy_row_it_appended(tmp_path, tamper):
    """End to end on the pinned SDK: the probe BUY goes through the real write fence (which
    appends its line and keeps the exact copy), the stop is refused at the sink, and only that
    pair is proof."""
    pytest.importorskip("ib_async")
    import ib_async

    from stock_agent.broker import BrokerError
    from stock_agent.probe_policy import probe_stop_cid
    from tests.test_ibkr_hold_all_writes import _rs, _rs_close, _rs_k, _rs_o

    async def go():
        lib, c, rc, t = await _rs(tmp_path)
        try:
            ref = "sa-probe-000000000001"
            path = wil.interlock_path(c.orders)
            r0 = wil.read_record(path)[0]
            if not r0.get("epoch_id"):
                r1 = wil.cas(path, r0["nonce"], r0["state"], expect=r0["state"], epoch_id="0000000000000001")
                if c._interlock_nonce == r0["nonce"]:
                    c._interlock_nonce = r1["nonce"]
            c._fence_rec = wil.read_record(path)[0]
            c._probe_stop_attempt = "0000000000000001"
            gen = c.session.connection_generation

            def admitted():                      # as probe_admitted: from here the probe may be out
                c._probe_sent, c._probe_gen, c._probe_ref = True, gen, ref
                c._probe_epoch = (c._fence_rec or {}).get("epoch_id")
                c._probe_budget, c._probe_wire_left = 1, 2
            k = _rs_k(lib)
            buy = ib_async.LimitOrder("BUY", 1, 30.0, orderRef=ref, tif="DAY", account="U0000001")
            c._send_fenced("submit", c.ib.placeOrder, k, buy, token=c._order_token(k, buy),
                           probe_lane=True, on_admit=admitted)
            assert len(t.frames) == 1 and c._probe_buy_row is not None
            assert c._probe_buy_row["ref"] == ref and c._probe_buy_row["epoch"] == "0000000000000001"
            o = _rs_o(lib, orderRef=probe_stop_cid(ref))
            with pytest.raises(BrokerError, match="not sent"):
                c._send_fenced("submit", c.ib.placeOrder, k, o, token=c._order_token(k, o), probe_stop=True,
                               sink=lambda: "the probe's fill evidence changed after the stop grant")
            assert len(t.frames) == 1
            if tamper == "buy_restamped":
                _restamp(c, "buy", "2026-12-01T15:00:00+00:00")
            elif tamper == "buy_row_dropped_from_memory":
                c._probe_buy_row = None
            assert c.probe_stop_not_handed(ref) is (tamper is None)
        finally:
            await _rs_close(c, rc)
    run(go())


def test_b7_1_the_row_schema_check_reads_no_clock(monkeypatch):
    from stock_agent.ibkr.client import IbkrClient
    import stock_agent.ibkr.client as cl

    class _NoClock(datetime):
        @classmethod
        def now(cls, tz=None):
            raise AssertionError("the proof read the wall clock")
    monkeypatch.setattr(cl, "datetime", _NoClock)
    assert IbkrClient._handed_at_ok("9000-01-01T00:00:00+00:00") is True        # schema only: the
    assert IbkrClient._handed_at_ok("2025-12-31T23:59:59+00:00") is False       # exact-row binding
    assert IbkrClient._handed_at_ok("2026-12-01T15:00:00") is False             # rejects the rest


# ================================================================ R2 / T2 raising lookup

def _raising_broker(broker, how):
    cls = type(broker)

    def boom(_self):
        raise OSError("synthetic durability read failure")
    if how == "property":
        ns = {"durable_hold_verified": property(boom)}
    else:
        def __getattribute__(self, name):
            if name == "durable_hold_verified":
                raise AttributeError(name)            # normal lookup fails ...
            return object.__getattribute__(self, name)

        def __getattr__(self, name):
            if name == "durable_hold_verified":
                raise OSError("synthetic durability read failure")    # ... and the fallback raises
            raise AttributeError(name)
        ns = {"__getattribute__": __getattribute__, "__getattr__": __getattr__}
    broker.__dict__.pop("durable_hold_verified", None)
    broker.__class__ = type(cls.__name__ + "Raising", (cls,), ns)


def _run_raising(world, tmp_path, monkeypatch, case, how, *, after_known_false):
    from stock_agent.execution import ExecutionEngine
    from tests.test_ibkr_b3 import _c_engine
    real_alert, real_run = ExecutionEngine.alert, ExecutionEngine.run_ibkr_probe

    async def run_probe(self, *a, **k):
        if after_known_false:
            self.broker.durable_hold_verified = lambda: False
        else:
            _raising_broker(self.broker, how)
        return await real_run(self, *a, **k)

    async def alert(self, sev, title, body, key=None):
        ok = await real_alert(self, sev, title, body, key=key)
        if after_known_false and sev == "critical" and "probe stop refused" in title:
            _raising_broker(self.broker, how)
        return ok
    monkeypatch.setattr(ExecutionEngine, "run_ibkr_probe", run_probe)
    monkeypatch.setattr(ExecutionEngine, "alert", alert)
    return _c_engine(world, tmp_path, monkeypatch, case, dedupe=True)


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("how", ["property", "getattr"])
def test_b7_2_a_raising_durability_lookup_is_unknown_and_pages(world, tmp_path, monkeypatch, case, how):
    from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
    eng, calls, crit = _run_raising(world, tmp_path, monkeypatch, case, how, after_known_false=False)
    assert "escaped" not in calls, calls.get("escaped")
    assert len(crit) >= 1, crit
    assert any(LATCH_UNVERIFIED_TEXT in b for _t, b in crit), crit


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("how", ["property", "getattr"])
def test_b7_2_a_raising_lookup_after_a_known_false_page_pages_again(world, tmp_path, monkeypatch, case, how):
    _eng, calls, crit = _run_raising(world, tmp_path, monkeypatch, case, how, after_known_false=True)
    assert "escaped" not in calls, calls.get("escaped")
    assert len(crit) == 2, [t for t, _b in crit]


@pytest.mark.parametrize("how", ["property", "getattr"])
def test_b7_2_the_observation_itself_is_unknown(world, tmp_path, monkeypatch, how):
    from tests.test_ibkr_hold_all_writes import _engine
    eng, _calls = _engine(world, tmp_path, monkeypatch)
    _raising_broker(eng.broker, how)
    assert eng._durable_observation() is None


# ================================================================ R3 never a blank body

class _Ex(Exception):
    pass


def _over_long(cls, *a):
    return cls(*a, "A" * 10000) if a else cls("A" * 10000)


@pytest.mark.parametrize("make", ["execution_error", "guard_broker_error", "empty_execution_error"])
def test_b7_3_a_body_only_reason_is_never_blank(make):
    from stock_agent.broker import BrokerError
    from stock_agent.execution import ExecutionError, _page_reason
    from stock_agent.scheduler import _exc_text
    e = {"execution_error": lambda: _over_long(ExecutionError),
         "guard_broker_error": lambda: _over_long(BrokerError, "guard"),
         "empty_execution_error": lambda: ExecutionError("")}[make]()
    for out in (_page_reason(e), _exc_text(e)):
        assert out.strip(), repr(out)
        assert "AAAA" not in out
        if make != "guard_broker_error":                  # nothing else left: the class name
            assert out == type(e).__name__, out


def test_b7_3_the_monitor_page_body_is_the_class_name_not_blank(world, tmp_path, monkeypatch):
    from stock_agent.execution import ExecutionError
    from tests.test_ibkr_hold_all_writes import _engine
    eng, _calls = _engine(world, tmp_path, monkeypatch)

    async def boom():
        raise _over_long(ExecutionError)
    eng.normalise_step = boom
    run(eng.monitor_tick())
    pages = [(t, b) for s, t, b in eng.alerts if t == "Account clean-up failed"]
    assert pages and all(b == "ExecutionError" for _t, b in pages), pages


def test_b7_3_a_hold_reason_from_an_over_long_run_is_never_blank():
    from stock_agent.ibkr.client import _page_safe
    from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
    assert _page_safe("A" * 10000) == PAGE_WITHHELD and bool(_page_safe("A" * 10000))
    assert page_safe_text("", 300) == ""                                     # nothing in, nothing out
    assert page_safe_text("refused: " + "A" * 10000, 300) == "refused:"      # the word before is kept


def test_b7_3_the_fixed_receipt_sentences_pass_the_filter_byte_exact():
    from stock_agent.logging_setup import page_safe_text
    from stock_agent.probe_policy import LATCH_RECEIPT_LABEL, LATCH_UNVERIFIED_TEXT, PROBE_STOP_UNVERIFIED
    for s in (LATCH_UNVERIFIED_TEXT, LATCH_RECEIPT_LABEL, PROBE_STOP_UNVERIFIED):
        assert page_safe_text(s, 1000) == s


# ================================================================ R4 / T3 end-to-end delivery

class _Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += timedelta(seconds=s)


class _Sink:
    """A fake Discord sink: records every description it is handed; ``results`` scripts the
    outcome per call (True / False / None / "raise"); the last one repeats."""
    token = "synthetic"
    channels = {"risk": "1", "announcements": "2"}

    def __init__(self, results):
        self.results, self.calls = list(results), []

    def options_channel(self, _k):
        return ""

    def build_critical_mention(self, _title):
        return None, {"parse": []}

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        self.calls.append(embeds[0]["description"])
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if r == "raise":
            raise RuntimeError("synthetic sink failure")
        return SendOutcome(ok=r)


class _NoTg:
    enabled = False


def _svc(tmp_path, sink, clock):
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    return _mono_from(AlertService(cfg, discord=sink, telegram=_NoTg(), outbox_path=tmp_path / "outbox.json",
                                   clock=clock), clock)


def _inc(svc):
    """B9: the dedicated incident path (None before B9, so the cells also run at the old head)."""
    return getattr(svc, "incidents", None)


def _all(svc):
    """B9: the ordinary outbox plus the dedicated incident queue (both must agree)."""
    return [*svc.outbox, *(_inc(svc).items if _inc(svc) is not None else [])]


def _mono_from(svc, clock):
    """B9: the incident path's monotonic timeline follows the test clock. B11 (lead R-G3): the
    fixture process is the incident delivery owner (as the bot scheduler is)."""
    if _inc(svc) is not None:
        svc.incidents._mono = lambda: clock().timestamp()
        svc.claim_incident_owner()
    return svc


def _sched(svc):
    """The REAL Scheduler._alert / _queue_ledger_alert on a minimal holder."""
    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    s = types.SimpleNamespace(_last_issue={}, alerts=svc, _pending_ledger_alerts=set())
    s._alert = types.MethodType(Scheduler._alert, s)
    s._queue_ledger_alert = types.MethodType(Scheduler._queue_ledger_alert, s)
    return s


def _persist(svc):
    """B10 lead N5b (4): with no loop attached an admission is in memory only; start() saves
    every not-yet-durable item first. B11 (lead R-G4): stop() now SEALS the instance (the
    process is ending), so a fixture that keeps using it persists with the owner's own save
    (the same writer start() calls; no loop attached = the owner thread) instead."""
    svc.incidents._save()


async def _flush(svc):
    """B9: the ordinary flush, then one pass of the dedicated incident drain."""
    try:
        await svc.flush()
    except RuntimeError:
        pass                                  # a raising sink: the item stays queued
    if _inc(svc) is not None:
        await svc.incidents.drain()


def _probe_engine(world, tmp_path, monkeypatch, svc):
    """The probe engine (lane refusal done, no page dedupe at the engine: the production sink
    never returns True), its alert sink wired to the REAL Scheduler path."""
    from tests.test_ibkr_b3 import _c_engine
    eng, _calls, _crit = _c_engine(world, tmp_path, monkeypatch, "lane")
    eng._alert_fn = _sched(svc)._alert
    eng.broker.durable_hold_verified = lambda: False
    eng.broker.probe_page_identity = lambda ref: {"ref": ref, "attempt": "a0000000000000001", "gen": 0,
                                                  "epoch": "n0000:0"}
    eng.broker.probe_event_mark = lambda: 1
    return eng


def _hold_page(eng):
    from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED
    from tests.test_ibkr_probe_lifecycle import REF
    run(eng._probe_hold_page(REF, "SPYX", "stop not listed", PROBE_STOP_UNVERIFIED, None))


def test_b7_4_a_false_first_delivery_then_a_changed_body_reaches_the_sink(world, tmp_path, monkeypatch):
    clock, sink = _Clock(), _Sink([False, True])
    svc = _svc(tmp_path, sink, clock)
    eng = _probe_engine(world, tmp_path, monkeypatch, svc)
    _hold_page(eng)
    run(_flush(svc))
    assert len(sink.calls) == 1                         # delivered False
    eng.broker.durable_hold_verified = lambda: True      # the body changes (durable verified)
    _hold_page(eng)
    clock.advance(16)              # B10 M1: the Discord sink's own 15 s backoff is shared by its items
    run(_flush(svc))
    assert len(sink.calls) == 2 and sink.calls[1] != sink.calls[0], sink.calls
    clock.advance(3600)
    run(_flush(svc))                                     # the un-acked first body is retried too
    first = sink.calls[0]
    assert sum(c.startswith(first) for c in sink.calls) == 2, sink.calls
    assert not any(k.startswith("probe-") for k in svc.active_keys)


@pytest.mark.parametrize("bad", [False, None, "raise"])
def test_b7_4_an_un_acked_identical_page_reaches_the_sink_again_but_bounded(world, tmp_path, monkeypatch, bad):
    clock, sink = _Clock(), _Sink([bad])
    svc = _svc(tmp_path, sink, clock)
    eng = _probe_engine(world, tmp_path, monkeypatch, svc)
    for _ in range(60):                                  # one engine pass per second for a minute
        _hold_page(eng)
        run(_flush(svc))
        clock.advance(1)
    assert len(sink.calls) >= 2, sink.calls             # reached the sink again
    assert len(sink.calls) <= 10, len(sink.calls)        # bounded (retry backoff), no tight loop
    assert len([it for it in _all(svc) if (it.event.key or "").startswith("probe-hold:")]) == 1


def test_b7_4_an_identical_known_identity_after_a_true_ack_is_not_resent(world, tmp_path, monkeypatch):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    eng = _probe_engine(world, tmp_path, monkeypatch, svc)
    for _ in range(5):
        _hold_page(eng)
        run(_flush(svc))
        clock.advance(10)
    assert len(sink.calls) == 1, sink.calls


def test_b7_4_the_scheduler_records_no_throttle_state_for_the_family(tmp_path):
    clock, sink = _Clock(), _Sink([False])
    svc = _svc(tmp_path, sink, clock)
    s = _sched(svc)
    for key in ("probe-stop:sa-probe-000000000001", "probe-lane:sa-probe-000000000001",
                "probe-hold:sa-probe-000000000001:stop", "ibkr:all-writes-held"):
        run(s._alert("critical", "t", "body one", key=key))
        run(s._alert("critical", "t", "body two", key=key))
        assert key not in s._last_issue
        assert [it.event.body for it in _all(svc) if it.event.key == key] == ["body one", "body two"]
        assert key not in svc.active_keys


def test_b7_4_control_other_alerts_keep_their_throttle(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    s = _sched(svc)
    run(s._alert("critical", "Broker unavailable during monitoring", "one", key="monitor-broker"))
    run(s._alert("critical", "Broker unavailable during monitoring", "two", key="monitor-broker"))
    assert [it.event.body for it in _all(svc)] == ["one"] and "monitor-broker" in s._last_issue


def test_b7_4_an_unknown_identity_identical_after_a_true_ack_is_bounded_by_the_remind_interval(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    s = _sched(svc)
    key = "probe-stop:sa-probe-000000000001"
    for _ in range(30):                                   # incident=None: unknown identity
        run(s._alert("critical", "SPYX: IBKR probe filled, stop not verified", "same text", key=key))
        run(_flush(svc))
        clock.advance(60)
    assert len(sink.calls) == 1, sink.calls               # 30 minutes < the 1 h remind interval
    clock.advance(3600)
    run(s._alert("critical", "SPYX: IBKR probe filled, stop not verified", "same text", key=key))
    run(_flush(svc))
    assert len(sink.calls) == 2
    run(s._alert("critical", "SPYX: IBKR probe filled, stop not verified", "changed text", key=key))
    run(_flush(svc))
    assert sink.calls[-1] == "changed text"                # a changed body goes at once


def _session(s):
    from stock_agent.ibkr.session import IbkrSession
    ss = types.SimpleNamespace(_marker_alerted=set(), settings=types.SimpleNamespace(account=None))
    ss.alert = lambda level, title, body, key: s._queue_ledger_alert(level, title, body, key=key)
    ss._say = types.MethodType(IbkrSession._say, ss)
    return ss


@pytest.mark.parametrize("key", ["all-writes-held", "all-writes-durable", "post-probe-held", "write-interlock"])
def test_b7_4_session_hold_pages_end_to_end(tmp_path, key):
    clock, sink = _Clock(), _Sink([False, True])
    svc = _svc(tmp_path, sink, clock)
    ss = _session(_sched(svc))
    ss._say("critical", "IBKR: every write held", "held; durable HOLD not verified", key)
    run(_flush(svc))                                      # delivered False
    ss._say("critical", "IBKR: every write held", "held; durable HOLD verified", key)   # changed
    clock.advance(16)              # B10 M1: the Discord sink's own 15 s backoff is shared by its items
    run(_flush(svc))
    assert sink.calls[-1].endswith("durable HOLD verified"), sink.calls
    # B10 lead M4c-D / M4d: a session page is outside the closed reminder inventory, so each
    # raise is one transition and one item (the session raises once per transition; see the
    # B10 report for the counts): five identical raises are five pages, never more
    for _ in range(5):
        ss._say("critical", "IBKR: every write held", "held; durable HOLD verified", key)
        clock.advance(1)
        run(_flush(svc))
    assert sink.calls.count("held; durable HOLD verified") == 6, sink.calls
    assert svc.incidents.items == []
    assert key not in ss._marker_alerted


def test_b7_4_control_other_session_pages_stay_one_shot(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    ss = _session(_sched(svc))
    ss._say("critical", "IBKR orders DB", "one", "orders-db")
    ss._say("critical", "IBKR orders DB", "two", "orders-db")
    assert [it.event.body for it in _all(svc)] == ["one"]


def test_b7_4_the_identity_handed_to_the_service_is_the_engine_s_full_identity(world, tmp_path, monkeypatch):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    eng = _probe_engine(world, tmp_path, monkeypatch, svc)
    seen = []
    real = svc.alert

    def spy(*a, **kw):
        seen.append(kw.get("incident"))
        return real(*a, **kw)
    svc.alert = spy
    _hold_page(eng)
    assert seen and isinstance(seen[0], dict), seen
    assert {"ref", "cause", "attempt", "gen", "epoch", "durable", "mark", "body"} <= set(seen[0]), seen[0]



# ================================================================ A chronology from the exact rows

def _witness_before_buy_in_both(c):
    """A backward clock between the BUY and the refusal: the two exact rows (journal AND
    memory) agree, but the witness is stamped before the BUY."""
    hp, rows = _rows(c)
    b_at = [r for r in rows if r.get("kind") == "order" and r.get("ref") == c._probe_ref][0]["at"]
    early = (datetime.fromisoformat(b_at) - timedelta(seconds=1)).isoformat()
    for r in rows:
        if "stage" in r:
            r["at"] = early
    _put(hp, rows)
    c._probe_stop_no_handoff["row"]["at"] = early


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_b7_a_a_witness_stamped_before_the_exact_buy_is_not_proof(tmp_path, monkeypatch, how):
    from tests.test_ibkr_b3 import _adapter_c
    out = _adapter_c(tmp_path, how, _witness_before_buy_in_both)
    assert out["nh"] is False, out["journal"]


# ================================================================ C variable first, never blank

def _client_run(tmp_path, body):
    from tests.test_ibkr_hold_all_writes import _probe

    async def go():
        ib, c = await _probe(tmp_path)
        try:
            body(c)
        finally:
            await c.aclose()
    run(go())


_LONG_WORDS = " ".join(["word"] * 400)                       # filterable, longer than any cut


def test_b7_c_a_long_connection_why_never_drops_the_fixed_suffix(tmp_path):
    def body(c):
        out = c._post_probe_lost(force=_LONG_WORDS)
        assert out.endswith(": every write held for the staffed broker route"), out[-80:]
        assert c._interlock_hold.endswith("for the staffed broker route")
    _client_run(tmp_path, body)


@pytest.mark.parametrize("raw", ["A" * 10000, ""])
def test_b7_c_the_latch_reason_is_never_blank(tmp_path, raw):
    def body(c):
        c._latch_all_writes(raw)
        assert c._all_writes_latch.startswith("every write latched: every write held"), c._all_writes_latch
    _client_run(tmp_path, body)


@pytest.mark.parametrize("raw", ["A" * 10000, ""])
def test_b7_c_an_engine_freeze_never_persists_or_shows_a_blank_reason(tmp_path, raw):
    def body(c):
        c.freeze_entries("probe_unprotected", raw)
        stored = wil.read_freezes(wil.freeze_path(c.orders))
        assert stored.get("probe_unprotected") == "new trades paused by the engine", stored
    _client_run(tmp_path, body)


@pytest.mark.parametrize("raw", ["A" * 10000, ""])
def test_b7_c_an_interlock_fault_reason_is_never_blank(tmp_path, raw):
    def body(c):
        c._interlock_hold = None
        c._interlock_fault(raw)
        assert c._interlock_hold == "the write interlock faulted", c._interlock_hold
    _client_run(tmp_path, body)


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_b7_c_a_long_on_disk_proof_started_never_drops_the_fixed_wording(tmp_path, dress):  # noqa: F811
    from tests.test_ibkr_bootstrap_interlock import _boot, _rec
    from tests.test_ibkr_r15_da1_postprobe import _cleared, _close, _p
    data = _cleared(tmp_path, dress)
    rec = _rec(_p(data))
    wil.cas(_p(data), rec["nonce"], rec["state"], expect=rec["state"], proof_started=_LONG_WORDS)

    async def go():
        ib, c, seen = await _boot(data, must_connect=False)
        try:
            held = _rec(_p(data))
            assert held["state"] == wil.HELD, held
            for txt in (str(held.get("why")), str(c._interlock_hold)):
                assert "never finished (hard stop): not retryable" in txt, txt
        finally:
            await _close(c)
    run(go())


def test_b7_c_the_read_only_page_body_is_never_blank(world, tmp_path, monkeypatch):
    from tests.test_ibkr_hold_all_writes import _engine
    eng, _calls = _engine(world, tmp_path, monkeypatch)
    eng._read_only_reason = lambda: "A" * 10000
    from stock_agent.logging_setup import page_safe_text
    assert page_safe_text(eng._read_only_reason()).strip()      # the filter itself is never blank


# ================================================================ E page_safe_text ordering

def test_b7_e_an_amount_whose_currency_straddles_the_cap_is_redacted_whole():
    from stock_agent.logging_setup import page_safe_text
    limit = 1100
    raw_cap = max(limit * 4, 4096)
    filler = ("1" * 20 + " ") * 209
    filler += "x" * (raw_cap - 1 - len("900.50") - len(filler) - 1) + " "
    text = filler + "900.50 USD and more"
    assert len(filler) + len("900.50") == raw_cap - 1 and text[raw_cap] == "U"
    out = page_safe_text(text, limit)
    assert "900.50" not in out, out[-60:]


def test_b7_e_the_cut_treats_nbsp_as_whitespace():
    from stock_agent.logging_setup import _cut_whole, page_safe_text
    assert _cut_whole("ab\u00a0cdef", 4) == "ab"
    assert page_safe_text("refused\u00a0" + "Z" * 500, 300) == "refused"


def test_b7_e_a_huge_input_is_bounded_in_time():
    import time
    from stock_agent.logging_setup import page_safe_text
    for text in ("orderId " + "1," * 500000, "order id " * 200000, "x" * 2000000,
                 "orderId='" + "a" * 1000000, "USD " * 500000):
        t0 = time.monotonic()
        out = page_safe_text(text, 300)
        assert time.monotonic() - t0 < 2.0
        assert out.strip()


# ================================================================ F id redaction (S-B6-2)

@pytest.mark.parametrize("raw,want", [
    ("order id 4321", "order id [id]"),
    ("perm id 4321", "perm id [id]"),
    ("Order ID 4321", "Order ID [id]"),
    ("order-id=4321", "order-id [id]"),
    ("orderIds 4321, 5678 left", "orderId [id] left"),
    ("permIds=4321,5678", "permId [id]"),
    ("OrderId:4321/5678", "OrderId [id]"),
    ("order ids 4321 / 5678, 9012", "order id [id]"),
    ("reqId 17", "reqId [id]"),
    ("req-id: 17", "req-id [id]"),
    ("Exec-ID: 0000e1.01.01", "Exec-ID [id]"),
    ("execution_ids 4321", "execution_id [id]"),
    ("orderId {4321}", "orderId [id]"),
    ("orderId <4321>", "orderId [id]"),
    ("orderId=[4321]", "orderId [id]"),
    ("refused (orderId 4321)", "refused (orderId [id])"),
    ("order\u00a0id\u00a04321", "order\u00a0id [id]"),
    ("orderId \u0664\u0663\u0662\u0661", "orderId [id]"),
])
def test_b7_f_the_id_is_removed(raw, want):
    from stock_agent.logging_setup import page_safe_text
    out = page_safe_text(raw, 300)
    assert out == want, out
    assert page_safe_text(out, 300) == out                  # idempotent


@pytest.mark.parametrize("raw", [
    "Unresolved broker intents will be recovered by client order ID on startup.",
    "no permId yet",
    "order id is missing",
    "the order identity is unknown",
    "orderId [id]", "permId [n]", "execId [REDACTED]",
])
def test_b7_f_prose_and_placeholders_are_kept(raw):
    from stock_agent.logging_setup import page_safe_text
    assert page_safe_text(raw, 300) == raw


def test_b7_f_an_unclosed_quote_never_swallows_later_prose():
    from stock_agent.logging_setup import page_safe_text
    out = page_safe_text("orderId='4321 refused' and the stop stays", 300)
    assert "4321" not in out and "refused" in out and "the stop stays" in out, out


def test_b7_f_no_stray_closing_bracket():
    from stock_agent.logging_setup import page_safe_text
    for raw in ("orderId=[4321]", "orderId {4321}", "orderId <4321>", "orderId=('4321')"):
        out = page_safe_text(raw, 300)
        assert out == "orderId [id]", out


# ================================================================ B8 D1-D3 (risk on B7 e3f0c60)

class _Tg:
    """A fake Telegram sink: scripted results (the last one repeats)."""
    enabled = True

    def __init__(self, results):
        self.results, self.calls = list(results), []

    async def send_message(self, html):
        self.calls.append(html)
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if r == "raise":
            raise RuntimeError("synthetic telegram failure")
        return r


class _NoDiscord(_Sink):
    token = ""


def _svc_unclaimed(tmp_path, sink, tg, clock):
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    return AlertService(cfg, discord=sink, telegram=tg, outbox_path=tmp_path / "outbox.json", clock=clock)


def _svc2(tmp_path, sink, tg, clock):
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    return _mono_from(AlertService(cfg, discord=sink, telegram=tg, outbox_path=tmp_path / "outbox.json",
                                   clock=clock), clock)


_FKEY = "probe-stop:sa-probe-000000000001"
_FTITLE = "SPYX: IBKR probe filled, stop not verified"


def _passes(svc, clock, n=60, body="same text", key=_FKEY):
    s = _sched(svc)
    for _ in range(n):                                    # one pass per second for a minute
        run(s._alert("critical", _FTITLE, body, key=key))
        run(_flush(svc))
        clock.advance(1)


@pytest.mark.parametrize("bad", [False, None])
def test_b8_d1_telegram_only_not_true_is_bounded(tmp_path, bad):
    clock, tg = _Clock(), _Tg([bad])
    svc = _svc2(tmp_path, _NoDiscord([True]), tg, clock)
    _passes(svc, clock)
    assert 2 <= len(tg.calls) <= 10, len(tg.calls)


@pytest.mark.parametrize("bad", [False, None])
def test_b8_d1_telegram_not_true_after_discord_succeeded_is_bounded(tmp_path, bad):
    clock, sink, tg = _Clock(), _Sink([True]), _Tg([bad])
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    assert len(sink.calls) == 1, len(sink.calls)          # delivered (exactly True), not re-sent
    assert len(tg.calls) <= 10, len(tg.calls)


@pytest.mark.parametrize("bad", [False, None])
def test_b8_d1_both_sinks_not_true_is_bounded(tmp_path, bad):
    clock, sink, tg = _Clock(), _Sink([bad]), _Tg([bad])
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    assert 2 <= len(sink.calls) <= 10 and len(tg.calls) <= 10, (len(sink.calls), len(tg.calls))


def test_b8_d2_a_truthy_non_bool_discord_ok_is_not_an_ack(tmp_path):
    clock, sink = _Clock(), _Sink([1])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    _passes(svc, clock, n=1)
    assert not svc.incidents._acked
    assert [it.event.key for it in _all(svc)] == [_FKEY]   # still queued: not delivered
    clock.advance(3600)
    run(_flush(svc))
    assert len(sink.calls) == 2                            # it reaches the sink again


def test_b8_d2_a_truthy_non_bool_telegram_result_is_not_an_ack(tmp_path):
    clock, tg = _Clock(), _Tg([1])
    svc = _svc2(tmp_path, _NoDiscord([True]), tg, clock)
    _passes(svc, clock, n=1)
    assert [it.event.key for it in _all(svc)] == [_FKEY]   # B12: still pending = never retired (was _sent)


def test_b8_d2_control_exactly_true_is_an_ack(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    _passes(svc, clock, n=5)
    assert len(sink.calls) == 1 and _all(svc) == []


class _RaiseFor(_Sink):
    """Raises for one page body, True for the rest."""

    def __init__(self, bad_body):
        super().__init__([True])
        self.bad = bad_body

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        if embeds[0]["description"] == self.bad:
            self.calls.append(self.bad)
            raise RuntimeError("synthetic sink failure")
        return await super().send_payload_once(ch, content=content, embeds=embeds, allowed_mentions=allowed_mentions)


def test_b8_d3_a_raising_family_page_does_not_stop_the_pass(tmp_path):
    clock = _Clock()
    sink = _RaiseFor("first page")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    s = _sched(svc)
    run(s._alert("critical", _FTITLE, "first page", key=_FKEY))
    run(s._alert("critical", "IBKR: every write held", "second page", key="ibkr:all-writes-held"))
    run(s._alert("warning", "Something else", "third page", key="other-warning"))
    run(_flush(svc))                                       # never stops the pass
    # B10 M1: the raise backs off the shared discord:risk route, so the second family page (same
    # route) waits for it; the ordinary page is never blocked
    assert "third page" in sink.calls and "second page" not in sink.calls, sink.calls
    assert svc.incidents._sinks_state["discord:risk"].attempts == 1               # backing off, in memory
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())
    assert sorted(it["key"] for it in saved["items"]) == sorted([_FKEY, "ibkr:all-writes-held"]), saved
    assert all("attempts" not in it for it in saved["items"]) and saved["sinks"] == {}, saved   # lead P2
    clock.advance(16)
    run(_flush(svc))
    # drain order (least recently attempted first): the raising page never starves the route
    assert sink.calls.count("second page") == 1, sink.calls
    left = [it.event.body for it in _all(svc)]
    assert left == ["first page"], left                    # the delivered ones were removed
    n = sink.calls.count("first page")
    run(_flush(svc))
    assert sink.calls.count("first page") == n             # backing off: not due again yet


@pytest.mark.parametrize("bad", [False, None])
def test_b8_d1_one_sink_acked_the_other_not_keeps_the_incident(tmp_path, bad):
    clock, sink, tg = _Clock(), _Sink([True]), _Tg([bad, bad, True])
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock, n=5)
    assert [it.event.key for it in _all(svc)] == [_FKEY]          # not discarded half-acked
    assert len(tg.calls) == 1                                      # backing off
    for _ in range(2):                                             # False again, then exactly True
        clock.advance(3600)
        run(_flush(svc))
    assert len(tg.calls) == 3
    assert _all(svc) == []                   # B12: retired (only an exactly-True ack retires)
    assert len(sink.calls) == 1                                    # Discord was not re-sent


def test_b8_d1_a_permanent_discord_rejection_never_drops_an_incident(tmp_path):
    from stock_agent.discord_alerts import SendOutcome

    class _Perm(_Sink):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            self.calls.append(embeds[0]["description"])
            return SendOutcome(ok=False, status_code=400, permanent_error=True, error="bad")
    clock, sink = _Clock(), _Perm([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    _passes(svc, clock)
    assert [it.event.key for it in _all(svc)] == [_FKEY]
    assert 2 <= len(sink.calls) <= 10, len(sink.calls)


def test_b8_d2_ordinary_alerts_keep_truthy_acks(tmp_path):
    clock, sink, tg = _Clock(), _Sink([1]), _Tg([1])
    svc = _svc2(tmp_path, sink, tg, clock)
    svc.alert("critical", "Ordinary", "legacy body", key="ordinary-key")
    run(_flush(svc))
    assert _all(svc) == [] and len(sink.calls) == 1               # legacy truthiness unchanged


class _Gated(_Sink):
    def __init__(self):
        super().__init__([True])
        self.gate = None

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        import asyncio
        self.calls.append(embeds[0]["description"])
        await self.gate.wait()
        from stock_agent.discord_alerts import SendOutcome
        return SendOutcome(ok=True)


def test_b8_d4_two_concurrent_flushes_send_a_queued_incident_once(tmp_path):
    import asyncio
    clock, sink = _Clock(), _Gated()
    svc = _svc2(tmp_path, sink, _NoTg(), clock)

    async def go():
        sink.gate = asyncio.Event()
        await _sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY)
        t1 = asyncio.ensure_future(svc.incidents.drain())       # B9: the dedicated drain
        t2 = asyncio.ensure_future(svc.incidents.drain())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sink.gate.set()
        await asyncio.gather(t1, t2)
        await svc.incidents.drain()
    run(go())
    assert sink.calls == ["one page"], sink.calls
    assert _all(svc) == []


# ================================================================ B8 T1 (tester on B7): key inventory

_CALLS = {"_alert", "alert", "_say", "_alert_once", "_queue_ledger_alert", "alert_and_flush", "block_entries"}

# reviewed: probe- / hold-looking page keys that are NOT probe-stop / probe-hold / all-writes /
# interlock pages (a new key must be added to the family or here, with a reason)
_NOT_FAMILY = {
    "probe-failed:X": "known not sent (pre-handoff broker rejection); the ambiguous branch is probe-unknown",
    "probe-ledger:X": "engine probe lifecycle",
    "probe-late:X": "client: the probe was recorded but not sent (one-shot record)",
    # risk scope ruling on B9: classified by transition / typed evidence, never by severity or "held"
    "sell-held:X": ("the per-contract own-SELL reservation / entry block, not a Stage-1 probe incident or an "
                    "all-writes latch"),
    "write-interlock-transport": ("a positively typed pre-proof connection failure with no changed interlock "
                                  "record and no new latch"),
    "ibkr-operator:hold-all-writes:X": "operator CLI confirmation: a unique timestamped key, never throttled",
    "opt-credit-probe-X": "options desk credit probe, not the IBKR stage-1 probe",
    "opt-credit-probe-unverified-X": "options desk credit probe",
    "ibkr-probe-filled:X": "info",
    "ibkr-probe-send": "positively pre-handoff send failure (probe_handed() is False)",
}


def _lit(n):
    """Every literal a key expression can take (B9: both branches of a conditional key)."""
    import ast
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return [n.value]
    if isinstance(n, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else "X" for v in n.values)]
    if isinstance(n, ast.IfExp):
        return (_lit(n.body) or []) + (_lit(n.orelse) or [])
    return None


def _emitted_page_keys():
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "stock_agent"
    out = {}
    for p in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(p.read_text())):
            k = None
            if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == ["key"]:
                k = _lit(node.value)
            elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name)):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                if name not in _CALLS:
                    continue
                for kw in node.keywords:
                    if kw.arg == "key":
                        k = _lit(kw.value)
                if k is None and name == "_say" and len(node.args) >= 4:
                    k = _lit(node.args[3])
                if k is None and name in ("block_entries", "_alert_once") and node.args:
                    k = _lit(node.args[0])
            for one in k or []:
                out.setdefault(one, p.name)
    return out


def test_b8_t1_every_emitted_probe_or_hold_page_key_is_in_the_family_or_reviewed():
    import re

    from stock_agent.probe_policy import is_incident_page_key
    keys = _emitted_page_keys()
    looks = {k: f for k, f in keys.items() if re.search(r"hold|held|interlock|all-writes|probe", k)}
    assert {"ibkr-post-probe-held", "probe-hold:X:X", "all-writes-held", "probe-stop:X"} <= set(looks), looks
    unreviewed = []
    for k, f in sorted(looks.items()):
        fam = is_incident_page_key(k) or is_incident_page_key("ibkr:" + k)
        if fam == (k in _NOT_FAMILY):
            unreviewed.append((f, k, "family" if fam else "not family"))
    assert unreviewed == [], unreviewed


@pytest.mark.parametrize("key", ["ibkr-post-probe-held", "ibkr-probe-monitor-down", "ibkr-probe-monitor",
                                 "ibkr-probe-recheck"])
def test_b8_t1_a_changed_scheduler_hold_reason_is_not_throttled(tmp_path, key):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    s = _sched(svc)
    run(s._alert("critical", "IBKR probe: connection changed, all writes held", "reason one", key=key))
    run(_flush(svc))
    clock.advance(60)
    run(s._alert("critical", "IBKR probe: connection changed, all writes held", "reason two", key=key))
    run(_flush(svc))
    assert sink.calls == ["reason one", "reason two"], sink.calls
    assert key not in s._last_issue


def test_b8_t1_an_identical_scheduler_hold_page_each_tick_is_bounded_by_the_remind_interval(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    _passes(svc, clock, n=120, body="held reason", key="ibkr-post-probe-held")
    assert sink.calls == ["held reason"]
    clock.advance(3600)
    _passes(svc, clock, n=1, body="held reason", key="ibkr-post-probe-held")
    assert len(sink.calls) == 2                            # re-reminded after the interval


def test_b8_a_reloaded_queued_hold_page_coalesces_with_an_identical_new_one(tmp_path):
    clock, sink = _Clock(), _Sink([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    ss = _session(_sched(svc))
    ss._say("critical", "IBKR: every write held", "held body", "all-writes-held")
    _persist(svc)                          # B10 N5b (4): no loop attached = memory until start saves
    svc2 = _svc2(tmp_path, sink, _NoTg(), clock)            # a restart reloads the outbox
    assert len(_all(svc2)) == 1
    _session(_sched(svc2))._say("critical", "IBKR: every write held", "held body", "all-writes-held")
    # B10 lead ruling (reload never coalesces): a reloaded item is never proof the new page was seen
    assert len(_all(svc2)) == 2 and [it.reloaded for it in _all(svc2)] == [True, False]


_COMBOS = [("discord", b) for b in (False, None, "raise")] + [("telegram", b) for b in (False, None, "raise")] \
    + [("both", b) for b in (False, None, "raise")]


@pytest.mark.parametrize("combo,bad", _COMBOS)
def test_b8_every_sink_combination_is_bounded_and_retried(tmp_path, combo, bad):
    clock = _Clock()
    sink = _Sink([bad]) if combo in ("discord", "both") else _NoDiscord([True])
    tg = _Tg([bad]) if combo in ("telegram", "both") else _NoTg()
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    n_d = len(sink.calls) if combo != "telegram" else None
    n_t = len(tg.calls) if combo != "discord" else None
    for n in (n_d, n_t):
        if n is not None:
            assert n <= 10, (combo, bad, n_d, n_t)
    assert max(n for n in (n_d, n_t) if n is not None) >= 2, (combo, bad, n_d, n_t)
    assert len(_all(svc)) == 1


@pytest.mark.parametrize("bad", [False, None, "raise"])
def test_b8_a_failing_discord_never_starves_the_telegram_mirror(tmp_path, bad):
    clock, sink, tg = _Clock(), _Sink([bad]), _Tg([True])
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    assert len(tg.calls) == 1, len(tg.calls)              # delivered there once (exactly True)
    assert 2 <= len(sink.calls) <= 10                     # Discord still retried, backing off
    assert len(_all(svc)) == 1                           # not discarded without the Discord ack


def test_b8_d3_a_raising_telegram_family_page_backs_off_and_never_blocks_the_ordinary_page(tmp_path):
    # B9 (lead ruling): the dedicated path logs a raising sink and backs off; nothing propagates
    clock, tg = _Clock(), _Tg(["raise"])
    sink = _NoDiscord([True])
    svc = _svc2(tmp_path, sink, tg, clock)
    s = _sched(svc)
    run(s._alert("critical", _FTITLE, "first page", key=_FKEY))
    svc.alert("critical", "Ordinary", "ordinary page", key="ordinary-key", mirror_telegram=False)
    run(svc.incidents.drain())
    # risk on B12 (4): turning Discord on changes the route names, so it comes after the
    # incident pass (a pending page would be HELD); the ordinary page then goes to Discord
    sink.token = "synthetic"
    run(svc.flush())
    assert "ordinary page" in sink.calls                   # the ordinary path is untouched
    assert [it.event.body for it in _all(svc)] == ["first page"]
    assert svc.incidents._sinks_state["telegram"].attempts == 1   # backing off (B10 P2: in memory)
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())
    assert "attempts" not in saved["items"][0] and saved["sinks"] == {}      # B10 P2: never persisted


# ================================================================ B8 (risk scoping): the monitor's hold page body

def _monitor_holder(svc, broker):
    from stock_agent.scheduler import StockAgentScheduler
    s = _sched(svc)
    s.__dict__.update(_shutdown=False, _probe_monitor_generation=None, _probe_monitor_at=None,
                      _probe_monitor_mark=None, PROBE_MONITOR_REFRESH_S=60.0, broker=broker,
                      engine=types.SimpleNamespace(invalidate_probe_proofs=lambda why: 0))
    s._session_broker = lambda: True
    s._broker_read_generation = lambda: None
    s._monitor_probe_stops = types.MethodType(StockAgentScheduler._monitor_probe_stops, s)
    return s


def _boom():
    raise OSError("synthetic")


@pytest.mark.parametrize("page", [None, _boom, lambda: "", lambda: None])
def test_b8_the_monitor_hold_page_without_a_receipt_is_unverified_never_the_bare_reason(tmp_path, page):
    from stock_agent.probe_policy import LATCH_RECEIPT_LABEL, LATCH_UNVERIFIED_TEXT
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    broker = types.SimpleNamespace(post_probe_hold_reason="the connection changed after the probe (generation 1 -> 2)")
    if page is not None:
        broker.post_probe_hold_page = page
    run(_monitor_holder(svc, broker)._monitor_probe_stops())
    body = [it.event.body for it in _all(svc) if it.event.key == "ibkr-post-probe-held"]
    assert len(body) == 1 and body[0].endswith(LATCH_UNVERIFIED_TEXT), body
    assert LATCH_RECEIPT_LABEL not in body[0]


@pytest.mark.parametrize("flag,durable,want", [(True, False, "verified"), (False, False, "unverified"),
                                               (1, False, "unverified"), (False, True, "verified")])
def test_b8_the_client_post_probe_page_is_strict_tri_state(tmp_path, flag, durable, want):
    from stock_agent.probe_policy import LATCH_RECEIPT_LABEL, LATCH_UNVERIFIED_TEXT

    def body(c):
        c._post_probe_hold = "the connection changed after the probe (generation 1 -> 2)"
        c._post_probe_verified = flag
        c.durable_hold_verified = lambda: durable
        out = c.post_probe_hold_page()
        if want == "verified":
            assert "durable HOLD verified by read-back" in out and LATCH_RECEIPT_LABEL in out, out
        else:
            assert out.endswith(LATCH_UNVERIFIED_TEXT) and LATCH_RECEIPT_LABEL not in out, out
        c._post_probe_hold = None
        assert c.post_probe_hold_page() is None
    _client_run(tmp_path, body)


def test_b8_the_monitor_hold_page_end_to_end_uses_the_client_receipt_and_a_changed_one_is_sent(tmp_path):
    from stock_agent.probe_policy import LATCH_RECEIPT_LABEL, LATCH_UNVERIFIED_TEXT
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    state = {"v": False}
    broker = types.SimpleNamespace(post_probe_hold_reason="held after the probe")
    broker.post_probe_hold_page = lambda: ("held after the probe; durable HOLD verified by read-back. "
                                           f"{LATCH_RECEIPT_LABEL}" if state["v"] else
                                           f"held after the probe. {LATCH_UNVERIFIED_TEXT}")
    s = _monitor_holder(svc, broker)
    for _ in range(5):
        run(s._monitor_probe_stops())
        run(_flush(svc))
        clock.advance(10)
    state["v"] = True                                      # the read-back now verified: changed
    run(s._monitor_probe_stops())
    run(_flush(svc))
    held = [c for c in sink.calls if c.startswith("held after the probe")]
    assert len(held) == 2 and held[0].endswith(LATCH_UNVERIFIED_TEXT) and LATCH_RECEIPT_LABEL in held[1], held


# ================================================================ B8 E2 (security S-B7-1): the right edge

_E2_LIMIT = 1100
_E2_CAP = max(_E2_LIMIT * 4, 4096)


def _e2_secrets(monkeypatch, *values):
    from stock_agent.config import Config
    monkeypatch.setattr(Config, "secret_values", classmethod(lambda cls: tuple(values)))


def _e2_text(shrink, target, cut_in, at):
    """``target`` placed so that its first ``cut_in`` characters lie before position ``at``,
    after a prefix of configured-secret copies that the redaction shrinks ~6x."""
    start = at - cut_in
    n = start // (len(shrink) + 1) - 1
    prefix = (shrink + " ") * n
    prefix += " " * (start - len(prefix))
    text = prefix + target + " tail words"
    assert text[at - cut_in:at - cut_in + len(target)] == target
    return text


def _synth(tag, n):
    return tag + "".join("abcdefghjk"[(i * 7) % 10] for i in range(n))


@pytest.mark.parametrize("at", [_E2_CAP, _E2_CAP + 512])
@pytest.mark.parametrize("kind", ["secret_with_space", "account", "amount", "exec_id", "long_secret"])
def test_b8_e2_nothing_straddling_the_cap_leaks_after_a_shrinking_prefix(monkeypatch, at, kind):
    from stock_agent.logging_setup import page_safe_text
    shrink = _synth("SYNTHSHRINK", 60)
    secret = _synth("SYNTHSEC", 20) + " " + _synth("PART", 20)
    long_secret = "\n".join(_synth("LONGSEC%d" % i, 80) for i in range(10))
    _e2_secrets(monkeypatch, shrink, secret, long_secret)
    target, frag = {
        "secret_with_space": (secret, secret[:12]),
        "account": ("D" + "U" + "0000001", "U000"),
        "amount": ("900.50 USD", "900.50"),
        "exec_id": ("0000e1a2.00000001.01.01", "0000e1a2"),
        "long_secret": (long_secret, "LONGSEC"),
    }[kind]
    for cut_in in sorted({1, 4, len(target) // 2, len(target) - 2}):
        if cut_in <= 0 or cut_in >= len(target):
            continue
        out = page_safe_text(_e2_text(shrink, target, cut_in, at), _E2_LIMIT)
        assert frag not in out and shrink[:12] not in out, (kind, at, cut_in, out[-80:])
        assert out.strip()


def test_b8_e2_text_before_the_cap_is_kept_and_a_secret_crossing_it_is_redacted_whole(monkeypatch):
    from stock_agent.logging_setup import page_safe_text
    secret = _synth("SYNTHSEC", 20) + " " + _synth("PART", 20)
    _e2_secrets(monkeypatch, secret)
    text = "refused " + " " * (_E2_CAP - 8 - 10) + secret + " after"
    out = page_safe_text(text, _E2_LIMIT)
    assert out.startswith("refused") and "SYNTHSEC" not in out and "PART" not in out, out[-60:]
    assert "after" not in out                              # beyond the cap: never in the working text


# ================================================================ B8 (lead's binding list): matrix, day bound, D3, D4

_MODES = ["off", True, False, None, "raise", 1]


def _mk_sinks(d, t):
    sink = _NoDiscord([True]) if d == "off" else _Sink([d])
    tg = _NoTg() if t == "off" else _Tg([t])
    return sink, tg


@pytest.mark.parametrize("d", _MODES, ids=str)
@pytest.mark.parametrize("t", _MODES, ids=str)
def test_b8_d1_the_full_matrix_is_bounded_per_sink(tmp_path, d, t):
    if d == "off" and t == "off":
        pytest.skip("no sink configured")
    clock = _Clock()
    sink, tg = _mk_sinks(d, t)
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    assert len(sink.calls) <= 10 and len(getattr(tg, "calls", [])) <= 10, (len(sink.calls), tg.__dict__)
    if (d is True or d == "off") and (t is True or t == "off"):     # 1 is not True
        assert _all(svc) == []                                     # every configured sink acked
    else:
        assert [it.event.key for it in _all(svc)] == [_FKEY]       # never discarded half-acked


@pytest.mark.parametrize("d,t", [("off", False), ("off", None), ("off", 1), (True, False), (True, None),
                                 (1, None), (False, False), (None, True), ("raise", "raise"), (True, True)],
                         ids=str)
def test_b8_d1_a_page_every_10_s_for_a_day_stays_at_the_backoff_bound(tmp_path, d, t):
    clock = _Clock()
    sink, tg = _mk_sinks(d, t)
    svc = _svc2(tmp_path, sink, tg, clock)
    s = _sched(svc)
    for _ in range(8640):
        run(s._alert("critical", _FTITLE, "same text", key=_FKEY))
        run(_flush(svc))
        clock.advance(10)
    bound = 24 * 3600 // 900 + 10                    # the 15 min backoff cap (remind is longer)
    assert len(sink.calls) <= bound and len(getattr(tg, "calls", [])) <= bound, \
        (len(sink.calls), len(getattr(tg, "calls", [])))


@pytest.mark.parametrize("where", ["discord", "telegram"])
def test_b8_d3_ordinary_items_around_a_raising_family_item_all_go_and_stay_gone(tmp_path, where):
    clock = _Clock()
    if where == "discord":
        sink, tg = _RaiseFor("family page"), _NoTg()
    else:
        class _TgRaiseFamily(_Tg):
            async def send_message(self, html):
                self.calls.append(html)
                if "family page" in html:
                    raise RuntimeError("synthetic telegram failure")
                return True
        sink, tg = _Sink([True]), _TgRaiseFamily([True])
    svc = _svc2(tmp_path, sink, tg, clock)
    svc.alert("critical", "Ordinary A", "ordinary critical", key="ord-a")
    run(_sched(svc)._alert("critical", _FTITLE, "family page", key=_FKEY))
    svc.alert("critical", "Ordinary B", "ordinary critical two", key="ord-b")
    svc.alert("warning", "Ordinary W", "ordinary warning", key="ord-w")
    svc.alert("info", "Ordinary I", "ordinary info", key="ord-i")
    run(_flush(svc))
    ordinary = ["ordinary critical", "ordinary critical two", "ordinary warning", "ordinary info"]
    for body in ordinary:
        assert sink.calls.count(body) == 1, (body, sink.calls)
    assert [it.event.body for it in _all(svc)] == ["family page"]
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())
    items = saved if isinstance(saved, list) else saved.get("outbox", saved.get("items", []))
    assert len(items) == 1, saved                                    # the removals were persisted
    for _ in range(3):
        clock.advance(3600)
        run(_flush(svc))
    for body in ordinary:
        assert sink.calls.count(body) == 1, (body, sink.calls)        # none re-sent


@pytest.mark.parametrize("result", [True, False])
def test_b8_d4_concurrent_flushes_send_once_for_true_and_false(tmp_path, result):
    import asyncio
    from stock_agent.discord_alerts import SendOutcome

    class _G(_Gated):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            self.calls.append(embeds[0]["description"])
            await self.gate.wait()
            return SendOutcome(ok=result)
    clock, sink = _Clock(), _G()
    svc = _svc2(tmp_path, sink, _NoTg(), clock)

    async def go():
        sink.gate = asyncio.Event()
        await _sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY)
        t1, t2 = asyncio.ensure_future(svc.incidents.drain()), asyncio.ensure_future(svc.incidents.drain())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sink.gate.set()
        await asyncio.gather(t1, t2)
    run(go())
    assert sink.calls == ["one page"], sink.calls


# ================================================================ B9 (lead ruling): the dedicated incident path

class _Hang(_Sink):
    """A black-hole Discord sink: never answers."""

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        import asyncio
        self.calls.append(embeds[0]["description"])
        await asyncio.Event().wait()


class _HangTg(_Tg):
    async def send_message(self, html):
        import asyncio
        self.calls.append(html)
        await asyncio.Event().wait()


class _Out(_Sink):
    """Discord returning a scripted SendOutcome (protocol errors, 429)."""

    def __init__(self, **outcome):
        super().__init__([False])
        self.outcome = outcome

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        self.calls.append(embeds[0]["description"])
        return SendOutcome(**self.outcome)


async def _scheduler_pass(svc):
    """The real scheduler alert step (asyncio.timeout(8) around flush(max_budget_sec=7)), then
    one pass of the incident drain (its own task in production)."""
    import asyncio
    try:
        async with asyncio.timeout(8):
            await svc.flush(max_budget_sec=7)
    except Exception:  # noqa: BLE001 - as the scheduler: deferred
        pass
    if _inc(svc) is not None:
        await svc.incidents.drain()


@pytest.mark.parametrize("retry_after", [1.0, 0.5])
def test_b9_a_discord_429_backs_off_and_still_tries_telegram(tmp_path, retry_after):
    clock, tg = _Clock(), _Tg([True])
    sink = _Out(ok=False, status_code=429, retry_after_sec=retry_after, error="rate_limited")
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    assert len(sink.calls) <= 10, len(sink.calls)                  # no fast-retry loop
    assert len(tg.calls) == 1                                      # the healthy sink was tried (True)
    assert [it.event.key for it in _all(svc)] == [_FKEY]           # not discarded without Discord


def test_b9_a_429_retry_after_is_a_floor_for_the_backoff(tmp_path):
    clock = _Clock()
    sink = _Out(ok=False, status_code=429, retry_after_sec=600.0, error="rate_limited")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    _passes(svc, clock, n=1)                              # the pass advanced the clock 1 s
    clock.advance(590)
    run(_flush(svc))
    assert len(sink.calls) == 1, sink.calls               # 591 s < the 600 s retry-after floor
    clock.advance(10)
    run(_flush(svc))
    assert len(sink.calls) == 2


@pytest.mark.parametrize("which", ["discord", "telegram"])
def test_b9_a_hanging_sink_under_the_real_budget_is_a_failed_attempt_and_the_other_sink_is_tried(tmp_path, which):
    import time as _t
    clock = _Clock()
    sink, tg = (_Hang([True]), _Tg([True])) if which == "discord" else (_Sink([True]), _HangTg([True]))
    svc = _svc2(tmp_path, sink, tg, clock)
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))
    t0 = _t.monotonic()
    run(_scheduler_pass(svc))
    assert _t.monotonic() - t0 < 8.0                              # inside the scheduler's real budget
    assert len(sink.calls) == 1 and len(tg.calls) == 1, (sink.calls, tg.calls)
    item = [it for it in _all(svc) if it.event.key == _FKEY]
    route = "discord:risk" if which == "discord" else "telegram"
    assert len(item) == 1 and svc.incidents._sinks_state[route].attempts == 1   # counted, backing off
    run(_scheduler_pass(svc))                                      # not due again yet
    assert len(sink.calls) == 1 and len(tg.calls) == 1


def test_b9_a_hanging_item_never_starves_the_next_incident(tmp_path):
    clock = _Clock()

    class _HangFirst(_Hang):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            if embeds[0]["description"] == "first page":
                return await super().send_payload_once(ch, content=content, embeds=embeds,
                                                       allowed_mentions=allowed_mentions)
            from stock_agent.discord_alerts import SendOutcome
            self.calls.append(embeds[0]["description"])
            return SendOutcome(ok=True)
    sink = _HangFirst([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    s = _sched(svc)
    run(s._alert("critical", _FTITLE, "first page", key=_FKEY))
    run(s._alert("critical", "IBKR: every write held", "second page", key="ibkr:all-writes-held"))
    for _ in range(2):
        run(_scheduler_pass(svc))
        clock.advance(16)          # B10 M1: the hang backs off the shared discord:risk route (15 s)
    assert sink.calls.count("second page") == 1, sink.calls
    assert [it.event.body for it in _all(svc)] == ["first page"]


def test_b9_an_external_cancellation_is_honoured_after_the_housekeeping(tmp_path):
    import asyncio
    clock, sink = _Clock(), _Hang([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))

    async def go():
        task = asyncio.ensure_future(svc.incidents.drain())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(go())
    inc = svc.incidents
    st = inc._sinks_state["discord:risk"]
    assert st.attempts == 1 and inc.items[0].last_error and "cancelled" in inc.items[0].last_error
    assert all(s.child is None or s.child.done() for s in inc._sinks_state.values()) and inc._draining is False
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())
    # persisted before propagating (B10 P2: the backoff itself is in memory only)
    assert [it["id"] for it in saved["items"]] == [inc.items[0].event.event_id] and not inc._dirty


def test_b9_stale_due_snapshot_two_concurrent_passes_send_the_second_item_once(tmp_path):
    import asyncio
    from stock_agent.discord_alerts import SendOutcome

    class _GateFirst(_Gated):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            body = embeds[0]["description"]
            self.calls.append(body)
            if body == "first page":
                await self.gate.wait()
                return SendOutcome(ok=True)
            return SendOutcome(ok=False, error="synthetic")
    clock, sink = _Clock(), _GateFirst()
    svc = _svc2(tmp_path, sink, _NoTg(), clock)

    async def one():
        await svc.flush()
        if _inc(svc) is not None:
            await svc.incidents.drain()

    async def go():
        sink.gate = asyncio.Event()
        s = _sched(svc)
        await s._alert("critical", _FTITLE, "first page", key=_FKEY)
        await s._alert("critical", "IBKR: every write held", "second page", key="ibkr:all-writes-held")
        a = asyncio.ensure_future(one())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        b = asyncio.ensure_future(one())
        await asyncio.sleep(0.05)
        sink.gate.set()
        await asyncio.gather(a, b)
    run(go())
    assert sink.calls.count("second page") == 1, sink.calls
    second = [it for it in _all(svc) if it.event.body == "second page"]
    assert len(second) == 1 and svc.incidents._sinks_state["discord:risk"].attempts == 1


def test_b9_overflow_rejects_the_newest_visibly_with_one_notice_and_no_ack(tmp_path):
    from stock_agent.incident_delivery import (DEGRADED_FULL, DEGRADED_FULL_TEXT, DEGRADED_NOT_RUNNING,
                                               DEGRADED_NOTICE_KEY)
    clock = _Clock()
    sink = _Out(ok=False, status_code=400, permanent_error=True, error="bad")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.incidents.cap = 1
    s = _sched(svc)
    run(s._alert("critical", _FTITLE, "first page", key=_FKEY))
    run(_flush(svc))
    for i in range(3):
        run(s._alert("critical", _FTITLE, f"newer page {i}", key=_FKEY))
    assert [it.event.body for it in svc.incidents.items] == ["first page"]   # the newest rejected
    # B10 lead N7 / P3: a SET of causes; the shown one is the highest priority (no loop is
    # attached in this test, so NOT_RUNNING outranks FULL)
    assert svc.incidents.state() == {"pending": 1, "not_durable": 0, "degraded": DEGRADED_NOT_RUNNING}
    assert DEGRADED_FULL in svc.incidents.causes
    assert _owed(svc) == [DEGRADED_FULL_TEXT]                                # ONE fixed notice (B12: slot)
    assert not svc.incidents._acked             # never an ack


def test_b9_ordinary_pressure_never_evicts_a_pending_incident(tmp_path):
    clock = _Clock()
    sink = _Out(ok=False, status_code=400, permanent_error=True, error="bad")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.config.ALERT_OUTBOX_MAX_ITEMS = 1
    run(_sched(svc)._alert("critical", _FTITLE, "strict page", key=_FKEY))
    run(_flush(svc))
    for i in range(5):
        svc.alert("critical", f"Ordinary {i}", f"ordinary body {i}", key=f"ordinary-{i}")
    run(_flush(svc))
    assert [it.event.body for it in svc.incidents.items] == ["strict page"]
    assert not svc.incidents._acked


def test_b9_no_sink_configured_is_visible_and_never_an_ack(tmp_path):
    from stock_agent.incident_delivery import DEGRADED_NO_SINK
    clock = _Clock()
    svc = _svc2(tmp_path, _NoDiscord([True]), _NoTg(), clock)
    _passes(svc, clock, n=5)
    assert [it.event.key for it in svc.incidents.items] == [_FKEY]
    assert DEGRADED_NO_SINK in svc.incidents.causes        # B10 N7: a set (NOT_RUNNING outranks it here)
    assert not svc.incidents._acked


def test_b9_after_a_restart_a_partial_ack_is_kept_and_only_the_missing_sink_is_sent(tmp_path):
    clock, sink, tg = _Clock(), _Sink([True]), _Tg([False])
    svc = _svc2(tmp_path, sink, tg, clock)
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))
    run(_flush(svc))
    assert len(sink.calls) == 1 and len(tg.calls) == 1
    sink2, tg2 = _Sink([True]), _Tg([True])
    svc2 = _svc2(tmp_path, sink2, tg2, clock)                       # restart: same data dir
    assert [it.event.body for it in svc2.incidents.items] == ["one page"]
    assert svc2.incidents.items[0].discord_done is True and not svc2.incidents._acked
    # B10 lead P2: the backoff is in memory only, so a restart retries the missing sink at once
    run(svc2.incidents.drain())
    assert sink2.calls == [] and len(tg2.calls) == 1                # the exactly-True Discord not re-sent
    clock.advance(16)
    run(svc2.incidents.drain())
    assert sink2.calls == [] and len(tg2.calls) == 1
    assert svc2.incidents.items == []
    # changed evidence after a restart is a new page; the identical one coalesces
    run(_sched(svc2)._alert("critical", _FTITLE, "changed page", key=_FKEY))
    assert [it.event.body for it in svc2.incidents.items] == ["changed page"]


def test_b9_reload_clamps_the_persisted_due_time_to_900_s(tmp_path):
    # B10 lead N3 / P2: no per-item due time exists any more; the only persisted wait is the
    # per-sink Retry-After entry. Same boot and 0 <= deadline - now <= wait + 1 s -> the
    # remaining time; anything else -> the FULL wait from now (never early, never longer).
    from stock_agent.incident_delivery import DEGRADED_RATE
    boot = "00000000-0000-0000-0000-00000000b007"
    clock = _Clock()
    base = clock().timestamp()

    def mono():
        return clock().timestamp() - base + 1000.0

    def mk(sink, boot_id=boot):
        # B12 lead R-N1 item 2: the store is loaded inside the owner claim, so the test's
        # monotonic clock and boot id are set BEFORE it
        s = _svc_unclaimed(tmp_path, sink, _NoTg(), clock)
        s.incidents._mono = mono
        s.incidents._boot = s.incidents._boot_w = boot_id
        s.claim_incident_owner()
        return s
    svc = mk(_Out(ok=False, status_code=429, retry_after_sec=86400.0, error="x"))
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))
    run(_flush(svc))
    sent_at = mono()
    assert svc.incidents._sinks_state["discord:risk"].rate_at == sent_at + 86400
    assert DEGRADED_RATE in svc.incidents.causes                   # a > 900 s wait is visible
    path = tmp_path / "alert_incidents.json"
    raw = json.loads(path.read_text())
    assert set(raw) == {"version", "items", "sinks", "notices"} and list(raw["sinks"]) == ["discord:risk"]
    entry = raw["sinks"]["discord:risk"]
    assert set(entry) == {"boot_id", "mono_deadline_ns", "wait_s", "not_before_at"} and entry["wait_s"] == 86400.0
    clock.advance(100)
    svc2 = mk(_Sink([True]))
    svc2.incidents.items
    assert svc2.incidents._sinks_state["discord:risk"].rate_at == pytest.approx(sent_at + 86400)   # remaining
    for tamper in ({"mono_deadline_ns": 10 ** 18}, {"mono_deadline_ns": 0}, {"boot_id": "ffffffff-0000"}):
        _write_store(path, json.dumps({**raw, "sinks": {"discord:risk": {**entry, **tamper}}}))
        s3 = mk(_Sink([True]))
        s3.incidents.items
        assert s3.incidents._sinks_state["discord:risk"].rate_at == pytest.approx(mono() + 86400), tamper
    _write_store(path, json.dumps(raw))
    s4 = mk(_Sink([True]), boot_id=None)                           # boot unknown: the full wait
    s4.incidents.items
    assert s4.incidents._sinks_state["discord:risk"].rate_at == pytest.approx(mono() + 86400)


def test_b9_the_fixed_sentences_survive_a_save_and_load_unclipped(tmp_path):
    from stock_agent.incident_delivery import MAX_PERSISTED_TEXT
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.probe_policy import LATCH_RECEIPT_LABEL, LATCH_UNVERIFIED_TEXT
    POST_PROBE_HANDOFF = IbkrClient.POST_PROBE_HANDOFF
    clock = _Clock()
    bodies = [f"every write held after the probe. {LATCH_UNVERIFIED_TEXT}",
              f"held; durable HOLD verified by read-back. {LATCH_RECEIPT_LABEL} {POST_PROBE_HANDOFF}"]
    assert all(len(b) <= MAX_PERSISTED_TEXT for b in bodies)
    svc = _svc2(tmp_path, _Out(ok=False, error="x"), _NoTg(), clock)
    for i, b in enumerate(bodies):
        run(_sched(svc)._alert("critical", _FTITLE, b, key=f"probe-hold:sa-probe-00000000000{i}:0"))
    _persist(svc)                          # B10 N5b (4): no loop attached = memory until start saves
    svc2 = _svc2(tmp_path, _Sink([True]), _NoTg(), clock)
    assert [it.event.body for it in svc2.incidents.items] == bodies


def _owed(svc):
    """B12 lead R-N1 item 3: the owed degraded notices travel ONLY on the incident path (one
    fixed slot per cause); none ever enters the ordinary outbox."""
    from stock_agent.incident_delivery import DEGRADED_NOTICE_KEY
    assert not [o for o in svc.outbox if (o.event.key or "").startswith(DEGRADED_NOTICE_KEY + ":")]
    return [it.event.body for it in svc.incidents._notices.values()]


def _write_store(path, text):
    import os
    path.write_text(text)
    os.chmod(path, 0o600)


def _doc(items, sinks=None):
    from stock_agent.incident_delivery import STORE_VERSION     # B11 Risk 1: v3 (required set)
    # B11 Risk 5: v3 also carries the owed degraded notices (strict: the key is required)
    return json.dumps({"version": STORE_VERSION, "items": items, "sinks": {} if sinks is None else sinks,
                       "notices": []})


def _good_item(**over):
    from stock_agent.incident_delivery import page_digest
    # B10 lead N3 / P2: no attempts / due / not-before per item (the backoff is in memory only)
    d = {"id": "alrt-0000000000000001", "key": _FKEY, "severity": "critical", "title": _FTITLE,
         "body": "one page", "channel_key": "risk", "telegram_mirror": None, "discord_done": False,
         "telegram_done": False, "created_at": "2026-12-04T15:00:00+00:00",
         "page_digest": page_digest(_FKEY, "critical", _FTITLE, "one page"), "identity": None,
         "required": None,         # B11 Risk 1: None = no destination was configured at admission
         # B12 lead R-N3: the route names + ALERT_ROUTE_EPOCH at admission (== _Sink + _NoTg, Config())
         "route_names": ["discord:announcements", "discord:risk"], "route_epoch": 0}
    d.update(over)
    return d


def test_b9_a_well_formed_store_loads(tmp_path):
    _write_store(tmp_path / "alert_incidents.json", _doc([_good_item()]))
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    assert [it.event.body for it in svc.incidents.items] == ["one page"] and svc.incidents.degraded is None
    assert svc.incidents.items[0].identity is None and not svc.incidents._acked


# B10: the per-item backoff fields are gone (lead P2; a stray one is an unknown key) and
# "info" is a valid severity (lead P5)
_BAD_ITEMS = [dict(id="alrt-1"), dict(key="ordinary-key"), dict(key="probe-stop:\u00e9"), dict(severity="debug"),
              dict(title="two\nlines"), dict(title=""), dict(body="   "), dict(body="x" * 1201),
              dict(channel_key=""), dict(discord_done=1), dict(telegram_done=None), dict(attempts=0),
              dict(next_due_at="2026-12-04T15:00:00+00:00"), dict(discord_not_before_at=None),
              dict(created_at="2026-12-04T15:00:00"),
              dict(created_at="2026-12-04T15:00:00+08:00"), dict(page_digest="ab"),
              dict(telegram_mirror=1), dict(telegram_mirror="yes"), dict(identity="ab"), dict(identity=1),
              dict(key="probe-stop:" + "a" * 128), dict(channel_key="x" * 65), dict(channel_key="r\u00e9"),
              dict(title="\ud800"), dict(extra=1),
              # B11 Risk 1: the required destination set is exact
              dict(required=[]), dict(required=[None, False]), dict(required=["risk", True]),
              dict(required=["discord:risk", 1]), dict(required=["discord:risk", True, 1]),
              dict(required="discord:risk"), dict(required=["telegram", True])]


@pytest.mark.parametrize("text", [
    '{"version": 2, "items": [], "sinks": {}, "x": 1}', '{"version": 2, "items": []}',
    '{"version": 1, "items": [], "sinks": {}}', '{"version": true, "items": [], "sinks": {}}',
    '{"version": 2, "items": [], "sinks": {}}',          # B11 Risk 1: the B10 v2 layout (unreleased)
    "[]", "not json", '{"version": 2, "version": 2, "items": [], "sinks": {}}',
    '{"version": 2, "items": [NaN], "sinks": {}}',
    "BIG", "DUPITEM", "TOOMANY", *[f"ITEM{i}" for i in range(len(_BAD_ITEMS))]])
def test_b9_the_store_is_parsed_strictly_and_a_bad_one_is_dropped_visibly(tmp_path, text):
    from stock_agent.incident_delivery import DEGRADED_STORE, DEGRADED_STORE_TEXT, MAX_FILE_BYTES
    if text == "BIG":
        text = _doc([_good_item()]) + " " * MAX_FILE_BYTES
    elif text == "DUPITEM":
        text = _doc([_good_item(), _good_item()])
    elif text == "TOOMANY":
        text = _doc([_good_item(id=f"alrt-{i:016x}") for i in range(33)])
    elif text.startswith("ITEM"):
        over = _BAD_ITEMS[int(text[4:])]
        item = _good_item(**{k: v for k, v in over.items() if k != "extra"})
        if "extra" in over:
            item["extra"] = 1
        text = _doc([item])
    _write_store(tmp_path / "alert_incidents.json", text)
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    assert svc.incidents.items == [] and svc.incidents.degraded == DEGRADED_STORE
    assert _owed(svc) == [DEGRADED_STORE_TEXT] and svc.incidents.load_refused is True   # B12: slot; reported
    assert not svc.incidents._acked


@pytest.mark.parametrize("kind", ["symlink", "fifo", "mode", "hardlink", "dir_mode"])
def test_b9_an_untrusted_store_file_is_never_followed_or_blocked_on(tmp_path, kind):
    import os
    from stock_agent.incident_delivery import DEGRADED_STORE
    path = tmp_path / "alert_incidents.json"
    good = _doc([_good_item()])
    if kind == "symlink":
        _write_store(tmp_path / "elsewhere.json", good)
        os.symlink(tmp_path / "elsewhere.json", path)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "mode":
        _write_store(path, good)
        os.chmod(path, 0o640)
    elif kind == "hardlink":
        _write_store(path, good)
        os.link(path, tmp_path / "second-link")
    else:
        _write_store(path, good)
        os.chmod(tmp_path, 0o770)
    try:
        svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
        assert svc.incidents.items == [] and svc.incidents.degraded == DEGRADED_STORE
    finally:
        os.chmod(tmp_path, 0o700)


def test_b9_a_planted_non_regular_target_is_never_replaced(tmp_path):
    import os
    from stock_agent.incident_delivery import DEGRADED_WRITE
    path = tmp_path / "alert_incidents.json"
    os.mkdir(path)
    svc = _svc2(tmp_path, _Out(ok=False, error="x"), _NoTg(), _Clock())
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))
    _persist(svc)                          # B10 N5b (4): the save is attempted at start
    # B10 N7 / P3: a set of causes (reading the planted directory is STORE, which outranks WRITE)
    assert path.is_dir() and DEGRADED_WRITE in svc.incidents.causes
    assert [it.event.body for it in svc.incidents.items] == ["one page"]      # kept in memory
    assert not list(tmp_path.glob(".alert_incidents.*"))                    # no orphaned temp


def test_b9_persisted_text_is_re_sanitised_on_load(tmp_path, monkeypatch):
    from stock_agent.config import Config
    from stock_agent.incident_delivery import page_digest
    secret = _synth("SYNTHROT", 24)
    body = f"held ({secret}) DU0000001"
    _write_store(tmp_path / "alert_incidents.json", _doc([
        _good_item(body=body, page_digest=page_digest(_FKEY, "critical", _FTITLE, body))]))
    monkeypatch.setattr(Config, "secret_values", classmethod(lambda cls: (secret,)))   # rotated in later
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    it = svc.incidents.items[0]
    assert secret not in it.event.body and "DU0000001" not in it.event.body, it.event.body
    assert it.digest == page_digest(_FKEY, "critical", _FTITLE, it.event.body)        # recomputed


def test_b9_a_corrupt_store_sends_one_fixed_notice(tmp_path):
    from stock_agent.incident_delivery import DEGRADED_STORE_TEXT
    _write_store(tmp_path / "alert_incidents.json", "{broken")
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    assert svc.incidents.items == []
    assert _owed(svc) == [DEGRADED_STORE_TEXT]


def test_b9_the_store_is_owner_only_and_atomic(tmp_path):
    import stat
    svc = _svc2(tmp_path, _Out(ok=False, error="x"), _NoTg(), _Clock())
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))
    _persist(svc)                          # B10 N5b (4): no loop attached = memory until start saves
    mode = stat.S_IMODE((tmp_path / "alert_incidents.json").stat().st_mode)
    assert mode == 0o600, oct(mode)
    assert not list(tmp_path.glob(".alert_incidents.*"))


def test_b9_a_session_worker_page_is_handed_to_the_loop_thread(tmp_path):
    import asyncio
    import threading
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    s = _sched(svc)
    # B10 lead N5b: admission happens synchronously on the caller's thread (memory only);
    # every disk save runs on the loop thread
    seen, results = [], []
    real = svc.incidents._save

    def spy(*a):
        seen.append(threading.get_ident())
        return real(*a)
    svc.incidents._save = spy

    async def go():
        svc.start_incident_delivery()
        loop_thread = threading.get_ident()
        seen.clear()
        th = threading.Thread(target=lambda: results.append(svc.alert(
            "critical", "IBKR: every write held", "held", key="ibkr:all-writes-held")))
        th.start()
        th.join()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if sink.calls:
                break
        await svc.stop_incident_delivery()
        return loop_thread
    loop_thread = run(go())
    from stock_agent.incident_delivery import Admission
    assert results == [Admission.QUEUED_NOT_DURABLE] and results[0].durable is False
    assert seen and set(seen) == {loop_thread}, (seen, loop_thread)          # saved on the loop thread
    assert sink.calls == ["held"] and svc.incidents.items == []


def test_b9_the_family_never_delays_the_ordinary_flush(tmp_path):
    import time as _t

    class _HangFamily(_Hang):
        async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
            if embeds[0]["description"] == "family page":
                return await super().send_payload_once(ch, content=content, embeds=embeds,
                                                       allowed_mentions=allowed_mentions)
            from stock_agent.discord_alerts import SendOutcome
            self.calls.append(embeds[0]["description"])
            return SendOutcome(ok=True)
    clock, sink = _Clock(), _HangFamily([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    run(_sched(svc)._alert("critical", _FTITLE, "family page", key=_FKEY))
    for sev in ("critical", "warning", "info"):
        svc.alert(sev, f"Ordinary {sev}", f"ordinary {sev}", key=f"ord-{sev}")
    t0 = _t.monotonic()
    run(svc.flush())
    assert _t.monotonic() - t0 < 1.0
    assert sorted(sink.calls) == ["ordinary critical", "ordinary info", "ordinary warning"], sink.calls
    assert svc.outbox == [] and [it.event.body for it in svc.incidents.items] == ["family page"]


def test_b9_the_real_scheduler_starts_and_stops_the_drain(tmp_path):
    import asyncio
    from stock_agent.scheduler import StockAgentScheduler
    clock, sink = _Clock(), _Hang([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    state = {}

    async def startup():
        state["running"] = svc.incidents._task is not None and not svc.incidents._task.done()
        await _sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if sink.calls:
                break
        raise RuntimeError("synthetic startup stop")

    async def report(*a, **k):
        return None
    holder = types.SimpleNamespace(alerts=svc, startup=startup, _report_exception=report, _shutdown=False)

    async def cleanup():
        await StockAgentScheduler._cleanup_incident_delivery(holder)
    holder._cleanup = cleanup
    with pytest.raises(RuntimeError, match="synthetic startup stop"):
        run(StockAgentScheduler.run(holder))
    assert state["running"] is True and sink.calls == ["one page"]
    assert svc.incidents._task is None
    item = svc.incidents.items[0]
    assert svc.incidents._sinks_state["discord:risk"].attempts == 1 and "cancelled" in (item.last_error or "")
    saved = json.loads((tmp_path / "alert_incidents.json").read_text())       # finalised on stop
    assert [d["id"] for d in saved["items"]] == [item.event.event_id] and "attempts" not in saved["items"][0]


# ================================================================ B9: security S-B8-1 / S-B8-2

def _sb81_prefix():
    return "?key=" + "a" * 4069 + " "


@pytest.mark.parametrize("first,second", [("password=firstline", "SECOND_LINE_CFG_SECRET_XYZ"),
                                          ("Bearer tok12345", "SECOND_LINE_BEARER_TAIL_XYZ")])
def test_b9_s_b8_1_a_multi_line_secret_across_the_cap_is_redacted_whole(monkeypatch, first, second):
    from stock_agent.logging_setup import page_safe_text
    secret = first + "\n" + second
    _e2_secrets(monkeypatch, secret)
    text = _sb81_prefix() + secret
    assert text.index("\n") < 4096 < text.index("\n") + 1 + len(second)
    out = page_safe_text(text, 300)
    assert "SECOND_LINE" not in out and "firstline" not in out and "tok12345" not in out, out


def test_b9_s_b8_1_a_composite_account_shaped_secret_never_leaks_its_suffix(monkeypatch):
    from stock_agent.logging_setup import page_safe_text, redact_text
    secret = "D" + "U0000001:" + _synth("SuperSecret", 6)
    _e2_secrets(monkeypatch, secret)
    for out in (page_safe_text("login " + secret, 300), redact_text("login " + secret, include_config_secrets=True)):
        assert "SuperSecret" not in out and "U0000001" not in out, out


def test_b9_s_b8_1_a_usd_newline_amount_straddling_the_cap_after_api_key_never_leaks():
    from stock_agent.logging_setup import page_safe_text
    text = "?key=" + "a" * 4077 + " api_key=USD\n900.50"
    assert text.index("\n") < 4096 < text.index("900.50") + 6
    out = page_safe_text(text, 300)
    assert "900.50" not in out and "900" not in out, out


_D9 = ["off", True, False, 1, "auth_err", "perm_err", "raise", "429_short", "429_long", "429_tiny"]
_T7 = ["off", True, False, None, 1, "ok", "raise"]


def _d_sink(mode):
    if mode == "off":
        return _NoDiscord([True])
    if mode in (True, False, 1, "raise"):
        return _Sink([mode])
    return {"auth_err": lambda: _Out(ok=False, status_code=401, auth_error=True, error="auth"),
            "perm_err": lambda: _Out(ok=False, status_code=400, permanent_error=True, error="bad"),
            "429_short": lambda: _Out(ok=False, status_code=429, retry_after_sec=0.1, error="rate_limited"),
            "429_tiny": lambda: _Out(ok=False, status_code=429, retry_after_sec=0.05, error="rate_limited"),
            "429_long": lambda: _Out(ok=False, status_code=429, retry_after_sec=30.0, error="rate_limited")}[mode]()


@pytest.mark.parametrize("d", _D9, ids=str)
@pytest.mark.parametrize("t", _T7, ids=str)
def test_b9_s_b8_2_the_9_by_7_matrix_is_bounded_per_sink_and_telegram_is_never_starved(tmp_path, d, t):
    if d == "off" and t == "off":
        pytest.skip("no sink configured")
    clock = _Clock()
    sink, tg = _d_sink(d), (_NoTg() if t == "off" else _Tg([t]))
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    n_t = len(getattr(tg, "calls", []))
    assert len(sink.calls) <= 10 and n_t <= 10, (len(sink.calls), n_t)
    if t != "off":
        assert n_t >= 1                                              # attempted in every cell
    if str(d).startswith("429") and t != "off":
        assert n_t >= 1, "Telegram starved behind a Discord 429"


# ================================================================ B9: producer keys / bodies (risk on B8 (4))

def _keyed_alerts(eng, monkeypatch):
    got = []

    async def alert(sev, title, body, key=None):
        got.append((sev, title, body, key))
        return True
    monkeypatch.setattr(eng, "alert", alert)
    monkeypatch.setattr(eng, "_hold_all_writes", lambda *a, **k: None, raising=False)
    return got


@pytest.mark.parametrize("handed,kind,want", [
    (lambda: True, "network", "probe-unknown:"), (lambda: 1 / 0, "network", "probe-unknown:"),
    (lambda: False, "network", "probe-unknown:"), (lambda: False, "rejected", "probe-failed:")],
    ids=["handed", "handed_raises", "uncertain_pre_handoff", "known_rejected"])
def test_b9_only_a_known_not_sent_probe_failure_stays_outside_the_family(world, tmp_path, monkeypatch,
                                                                         handed, kind, want):
    from stock_agent.broker import BrokerError
    from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED, is_incident_page_key
    from tests.test_ibkr_b4 import _eng, _fake_intent
    eng = _eng(world, tmp_path, monkeypatch)
    monkeypatch.setattr(eng.ledger, "get_intent", lambda iid: None)
    monkeypatch.setattr(eng.broker, "probe_handed", handed, raising=False)
    got = _keyed_alerts(eng, monkeypatch)
    run(eng._probe_failed(_fake_intent(), BrokerError(kind, "synthetic", uncertain=kind != "rejected")))
    assert len(got) == 1 and got[0][3].startswith(want), got
    assert is_incident_page_key(got[0][3]) is (want == "probe-unknown:")
    body = got[0][2]
    if want == "probe-failed:":
        assert "Nothing is at IBKR" in body
    elif "frame was handed" in body:                   # the ratified q7b receipt (risk on df08ece (6))
        assert body == eng._q7b_page(buy_verified=False, stop=PROBE_STOP_UNVERIFIED,
                                     observed="buy_failed_after_handoff"), body
        assert handed() is True                        # Risk 7 (B11): definite only on exactly True
    elif kind != "rejected" and handed is not None and not _hook_is_false(handed):
        # Risk 7 (B11, lead ruling): a raising hook keeps the latch, worded as a POSSIBLE handoff
        assert body == eng._q7b_page(buy_verified=False, stop=PROBE_STOP_UNVERIFIED,
                                     observed="buy_failed_after_possible_handoff"), body
    else:
        assert body.endswith(PROBE_STOP_UNVERIFIED), body


def _hook_is_false(handed):
    try:
        return handed() is False
    except Exception:  # noqa: BLE001 - a raising hook is not False
        return False


def _send_sched(handed, boom):
    from types import SimpleNamespace
    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    pages = []

    async def alert(sev, title, body, *, key=None):
        pages.append((sev, title, body, key))

    async def probe_book(symbol, *, max_age_s=60):
        return None

    async def run_ibkr_probe(quote):
        raise boom
    broker = SimpleNamespace(prepare_probe=lambda **kw: None)
    if handed is not None:
        broker.probe_handed = handed
    s = SimpleNamespace(broker=broker, prices=SimpleNamespace(probe_book=probe_book), _alert=alert,
                        engine=SimpleNamespace(run_ibkr_probe=run_ibkr_probe), _session_broker=lambda: True,
                        _entries_enabled=lambda: True, _broker_protection_key=(1, None))
    return (lambda: Scheduler._maybe_send_probe(s)), pages


@pytest.mark.parametrize("handed,want", [(lambda: False, "ibkr-probe-send"), (lambda: True, "ibkr-probe-send-unknown"),
                                         (lambda: 1 / 0, "ibkr-probe-send-unknown"), (lambda: None, "ibkr-probe-send-unknown"),
                                         (None, "ibkr-probe-send-unknown")],
                         ids=["pre_handoff", "handed", "raises", "not_bool", "missing"])
def test_b9_a_probe_send_failure_that_may_have_reached_ibkr_is_a_family_page(handed, want):
    from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED, is_incident_page_key
    secret_detail = "detail-" + "0000"
    go, pages = _send_sched(handed, RuntimeError(secret_detail))
    run(go())
    assert [p[3] for p in pages] == [want], pages
    assert is_incident_page_key(want) is (want != "ibkr-probe-send")
    if want != "ibkr-probe-send":
        assert pages[0][2].endswith(PROBE_STOP_UNVERIFIED) and secret_detail not in pages[0][2], pages[0][2]
        assert "heck IBKR" not in pages[0][2]


def test_b9_the_monitor_coverage_bodies_carry_the_exact_sentence_and_no_detail():
    import inspect
    from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED
    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    assert PROBE_STOP_UNVERIFIED == "Status or coverage unverified."
    src = inspect.getsource(Scheduler)
    for key in ("ibkr-probe-monitor-down", "ibkr-probe-monitor", "ibkr-probe-recheck"):
        i = src.index(f'key="{key}"')
        call = src[src.rindex("await self._alert(", 0, i):i]
        assert "{PROBE_STOP_UNVERIFIED}" in call and "heck IBKR" not in call, (key, call)
        assert "{failed}" not in call and "_exc_text" not in call, (key, call)


def test_b9_each_degraded_cause_gets_its_own_single_notice(tmp_path):
    from stock_agent.incident_delivery import DEGRADED_FULL_TEXT, DEGRADED_STORE_TEXT
    _write_store(tmp_path / "alert_incidents.json", "{broken")
    svc = _svc2(tmp_path, _Out(ok=False, error="x"), _NoTg(), _Clock())
    svc.incidents.cap = 1
    s = _sched(svc)
    for i in range(3):
        run(s._alert("critical", _FTITLE, f"page {i}", key=f"probe-stop:sa-probe-00000000000{i}"))
    notes = _owed(svc)
    assert notes == [DEGRADED_STORE_TEXT, DEGRADED_FULL_TEXT], notes


# ================================================================ B9: risk on B9 (b) Retry-After

class _Timed429(_Sink):
    """Discord that always answers 429 with a scripted Retry-After; records the send times."""

    def __init__(self, clock, retry_after):
        super().__init__([False])
        self.clock, self.retry_after, self.at = clock, retry_after, []

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        self.calls.append(embeds[0]["description"])
        self.at.append(self.clock().timestamp())
        return SendOutcome(ok=False, status_code=429, retry_after_sec=self.retry_after, error="rate_limited")


class _TimedTg(_Tg):
    def __init__(self, clock, results):
        super().__init__(results)
        self.clock, self.at = clock, []

    async def send_message(self, html):
        self.at.append(self.clock().timestamp())
        return await super().send_message(html)


@pytest.mark.parametrize("ra", [0.1, 30.0, 2000.0, 1e9, -5.0, float("nan"), "soon"], ids=str)
def test_b9_risk_b_a_retry_after_is_honoured_per_sink_and_never_silences_the_item(tmp_path, ra):
    from stock_agent.incident_delivery import DEGRADED_RATE, IDLE_WAKE_S, MAX_REEVAL_S, valid_retry_after
    clock = _Clock()
    sink, tg = _Timed429(clock, ra), _TimedTg(clock, [False])
    svc = _svc2(tmp_path, sink, tg, clock)
    run(_sched(svc)._alert("critical", _FTITLE, "one page", key=_FKEY))
    t0, horizon, step = clock().timestamp(), 3000, 5
    degraded_seen = []
    while clock().timestamp() - t0 <= horizon:
        run(svc.incidents.drain())
        now = clock().timestamp()
        # B10 lead M1 / N3 (per-sink assertions): the pass is re-run at least every 5 s; each
        # sink has its own wait: Telegram's backoff never exceeds 900 s, Discord's wait is
        # exactly its own valid Retry-After (or its backoff), never shared with Telegram
        assert svc.incidents._next_wake() <= IDLE_WAKE_S
        tst, dst = svc.incidents._sinks_state.get("telegram"), svc.incidents._sinks_state.get("discord:risk")
        assert tst is not None and tst.rate_at is None and (tst.next_at or now) - now <= MAX_REEVAL_S
        assert dst is not None and (dst.next_at or now) - now <= MAX_REEVAL_S
        if valid_retry_after(ra) is not None and dst.rate_at is not None:
            assert dst.rate_at - sink.at[-1] == pytest.approx(valid_retry_after(ra))
        degraded_seen.append(DEGRADED_RATE in svc.incidents.causes)
        clock.advance(step)
    valid = valid_retry_after(ra)
    assert len(sink.at) <= horizon / 900 + 10 and len(tg.at) <= horizon / 900 + 10, (len(sink.at), len(tg.at))
    if valid is not None:                                            # never sent to before its not-before
        assert all(b - a >= valid for a, b in zip(sink.at, sink.at[1:])), sink.at
    assert len(sink.at) >= 2 if (valid or 0) < horizon / 2 else len(sink.at) >= 1
    gaps = [b - a for a, b in zip([t0] + tg.at, tg.at + [t0 + horizon])]
    assert tg.at and max(gaps) <= MAX_REEVAL_S + step, gaps        # Telegram attempted throughout
    assert any(degraded_seen) is (valid is not None and valid > MAX_REEVAL_S), degraded_seen
    assert svc.incidents.items and not svc.incidents._acked           # never an ack


# ================================================================ B9: risk on B9 (a) byte-identical reload

class _Wire(_Sink):
    """Discord recording the exact wire payload; never acks (the page stays queued)."""

    def __init__(self):
        super().__init__([False])
        self.wire = []

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        self.calls.append(embeds[0]["description"])
        self.wire.append(json.dumps([ch, content, embeds, allowed_mentions], sort_keys=True))
        return SendOutcome(ok=False, status_code=500, error="x")


class _WireTg(_Tg):
    def __init__(self):
        super().__init__([False])


def _family_producer_keys():
    from stock_agent.probe_policy import is_incident_page_key
    keys = sorted(k.replace("X", "sa-probe-000000000001") for k in _emitted_page_keys()
                  if is_incident_page_key(k) or is_incident_page_key("ibkr:" + k))
    return keys + ["ibkr:" + k for k in ("all-writes-held", "all-writes-durable", "post-probe-held", "write-interlock")]


def _producer_bodies():
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT, PROBE_STOP_UNVERIFIED, probe_q7b_page
    return [probe_q7b_page(durable_verified=False, buy_verified=False, stop=PROBE_STOP_UNVERIFIED,
                           observed="buy_failed_after_handoff"),
            probe_q7b_page(durable_verified=True, buy_verified=True, stop=PROBE_STOP_UNVERIFIED),
            f"every write held after the probe. {LATCH_UNVERIFIED_TEXT}", IbkrClient.POST_PROBE_HANDOFF,
            f"The read-only probe stop check did not complete. New entries are paused. {PROBE_STOP_UNVERIFIED}",
            "held: $900.00 cash, orderId 4321, acct " + "DU" + "0000001\n\tline two \u00e9",
            "x " * 900]


@pytest.mark.parametrize("key", _family_producer_keys())
def test_b9_risk_a_a_reloaded_page_is_byte_identical_on_every_sink(tmp_path, key):
    from types import SimpleNamespace
    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    n = 0
    for entry in ("scheduler", "session"):
        for d_on, t_on in ((True, False), (False, True), (True, True)):
            for body in _producer_bodies():
                n += 1
                d = tmp_path / f"c{n}"
                d.mkdir(mode=0o700)
                clock = _Clock()

                def sinks():
                    return (_Wire() if d_on else _NoDiscord([True])), (_WireTg() if t_on else _NoTg())
                da, ta = sinks()
                a = _svc2(d, da, ta, clock)
                if entry == "scheduler":
                    run(_sched(a)._alert("critical", _FTITLE, body, key=key))
                else:
                    Scheduler._queue_ledger_alert(SimpleNamespace(alerts=a), "critical", _FTITLE, body, key=key)
                assert len(a.incidents.items) == 1 and a.outbox == [], (entry, key)
                run(a.incidents.drain())
                clock.advance(200)                                   # past the delayed-delivery note
                db, tb = sinks()
                b = _svc2(d, db, tb, clock)                          # the restart
                assert len(b.incidents.items) == 1
                run(a.incidents.drain())
                run(b.incidents.drain())
                if d_on:
                    assert len(da.wire) == 2 and db.wire == da.wire[1:], (key, entry, body[:40])
                if t_on:
                    assert len(ta.calls) == 2 and tb.calls == ta.calls[1:], (key, entry, body[:40])
                ea, eb = a.incidents.items[0].event, b.incidents.items[0].event
                assert (ea.severity, ea.channel_key, ea.category, ea.fields, ea.embeds, ea.mirror_telegram) == \
                       (eb.severity, eb.channel_key, eb.category, eb.fields, eb.embeds, eb.mirror_telegram)


def test_b9_risk_a_e_every_family_producer_sends_critical_with_default_attributes():
    """Static: every call site in stock_agent whose literal key is a family key passes a
    critical / warning severity and none of category / fields / embeds / mirror_telegram /
    resolved; the two AlertService entry points for computed keys pass none for the family."""
    import ast
    import pathlib
    from stock_agent.probe_policy import is_incident_page_key
    root = pathlib.Path(__file__).resolve().parent.parent / "stock_agent"
    extras = {"category", "fields", "embeds", "mirror_telegram", "resolved"}
    seen, bad = 0, []
    for p in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(p.read_text())):
            if not isinstance(node, ast.Call) or not isinstance(node.func, (ast.Attribute, ast.Name)):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
            if name not in _CALLS:
                continue
            keys = None
            for kw in node.keywords:
                if kw.arg == "key":
                    keys = _lit(kw.value)
            if keys is None and name == "_say" and len(node.args) >= 4:
                keys = _lit(node.args[3])
            if not keys or not any(is_incident_page_key(k) or is_incident_page_key("ibkr:" + k) for k in keys):
                continue
            seen += 1
            sev = _lit(node.args[0]) if node.args else None
            if sev is None or not set(sev) <= {"critical", "warning"} \
                    or {kw.arg for kw in node.keywords} & extras or any(kw.arg is None for kw in node.keywords):
                bad.append((p.name, node.lineno, sev))
    assert seen >= 15 and bad == [], (seen, bad)
    import inspect
    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    assert "self.alerts.alert(severity, title, body, key=key)" in inspect.getsource(Scheduler._queue_ledger_alert)
    src = inspect.getsource(Scheduler._alert)
    assert "self.alerts.alert(severity, title, body, key=key, **routing)" in src
    assert 'routing["incident"] = incident' in src and "mirror" not in src and "fields" not in src


@pytest.mark.parametrize("extra", [dict(severity="info"), dict(fields=[("a", "b", False)]),
                                   dict(embeds=[{"title": "t"}]), dict(mirror_telegram=True),
                                   dict(mirror_telegram=False), dict(category="RISK")], ids=str)
def test_b9_risk_e_an_unsupported_family_page_is_admitted_by_the_incident_path(tmp_path, extra, caplog):
    # B10 lead N4 / N4a / P5 (replaces the B9 refusal): never the ordinary outbox; display-only
    # extras are dropped with the fixed suffix + an error log (names / counts only) + the
    # UNSUPPORTED cause; routing controls are honoured exactly; "info" is admitted as is
    from stock_agent.alerts import AlertCategory
    from stock_agent.incident_delivery import (DEGRADED_NOTICE_KEY, DEGRADED_UNSUPPORTED, DEGRADED_UNSUPPORTED_TEXT,
                                               DETAILS_SUFFIX)
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    kw = dict(extra)
    sev = kw.pop("severity", "critical")
    if "category" in kw:
        kw["category"] = next(c for c in AlertCategory if c != AlertCategory.GENERAL)
    with caplog.at_level("ERROR"):
        res = svc.alert(sev, _FTITLE, "one page", key=_FKEY, **kw)
    notices = _owed(svc)
    assert res and svc.outbox == [] and not svc.active_keys                     # never the ordinary path
    [it] = svc.incidents.items
    display = {"fields", "embeds", "category"} & set(kw)
    assert notices == ([DEGRADED_UNSUPPORTED_TEXT] if display else [])          # one fixed notice
    if display:
        assert it.event.body == f"one page\n\n{DETAILS_SUFFIX}" and DEGRADED_UNSUPPORTED in svc.incidents.causes
        msgs = [r.getMessage() for r in caplog.records if "unsupported details dropped" in r.getMessage()]
        assert msgs and all("'a'" not in m and "'b'" not in m and "'t'" not in m for m in msgs), msgs
        assert all(f"{n}=" in msgs[0] for n in display)
    else:
        assert it.event.body == "one page" and DEGRADED_UNSUPPORTED not in svc.incidents.causes
    assert it.telegram_mirror is kw.get("mirror_telegram")
    assert it.route == ("announcements" if sev == "info" else "risk") and it.event.severity.value == sev


def test_b9_risk_b_the_degraded_causes_are_a_fixed_set():
    import stock_agent.incident_delivery as m
    # B10 lead N7 / P3: the closed set and its display priority (test-pinned)
    assert m.CAUSE_ORDER == (m.DEGRADED_NOT_OWNER, m.DEGRADED_STOPPED, m.DEGRADED_STORE, m.DEGRADED_ROUTE,
                             m.DEGRADED_WRITE,
                             m.DEGRADED_NOT_RUNNING, m.DEGRADED_NO_SINK, m.DEGRADED_FULL, m.DEGRADED_REFUSED,
                             m.DEGRADED_UNSUPPORTED, m.DEGRADED_RESET, m.DEGRADED_RATE)
    # B11: + NOT_OWNER / STOPPED (lead R-G3 / R-G4) and REFUSED (Risk 4) = 11; B12: + ROUTE (R-N3)
    assert m.DEGRADED_CAUSES == set(m.CAUSE_ORDER) and len(m.CAUSE_ORDER) == 12
    assert set(m.NOTICE_TEXT) == {m.DEGRADED_FULL, m.DEGRADED_STORE, m.DEGRADED_WRITE, m.DEGRADED_RATE,
                                  m.DEGRADED_UNSUPPORTED, m.DEGRADED_RESET, m.DEGRADED_REFUSED,
                                  m.DEGRADED_ROUTE}  # fixed texts only


def test_b9_risk_a_enqueue_filtering_leaves_every_real_producer_body_unchanged(tmp_path):
    """The enqueue-time page filter (that makes a reload byte-identical) is a no-op for every
    fixed producer text: the rendered page is what B8 rendered."""
    for i, body in enumerate(_producer_bodies()[:5]):
        sink = _Wire()
        d = tmp_path / f"r{i}"
        d.mkdir(mode=0o700)
        svc = _svc2(d, sink, _NoTg(), _Clock())
        run(_sched(svc)._alert("critical", _FTITLE, body, key=_FKEY))
        run(svc.incidents.drain())
        ch, content, embeds, mentions = json.loads(sink.wire[0])
        assert embeds[0]["description"] == body and embeds[0]["title"].endswith(_FTITLE), body


# ================================================================ B9: test T2-T5 + risk scope pins

class _RaiseOrdinary(_Sink):
    """Discord raising on every ordinary alert, exactly True for the family page."""

    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        from stock_agent.discord_alerts import SendOutcome
        body = embeds[0]["description"]
        self.calls.append(body)
        if body.startswith("ordinary"):
            raise RuntimeError("synthetic ordinary sink failure")
        return SendOutcome(ok=True)


class _HangOrdinary(_Sink):
    async def send_payload_once(self, ch, *, content=None, embeds=None, allowed_mentions=None):
        import asyncio
        from stock_agent.discord_alerts import SendOutcome
        body = embeds[0]["description"]
        self.calls.append(body)
        if body.startswith("ordinary"):
            await asyncio.Event().wait()
        return SendOutcome(ok=True)


async def _wait_for(pred, n=200):
    import asyncio
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return pred()


def test_b9_t2_an_ordinary_alert_raising_every_pass_never_blocks_the_family_page(tmp_path):
    import asyncio
    clock, sink = _Clock(), _RaiseOrdinary([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)

    async def go():
        svc.start_incident_delivery()
        try:
            svc.alert("critical", "Ordinary critical", "ordinary critical", key="ord-crit")   # sorted first
            await _sched(svc)._alert("critical", _FTITLE, "family page", key=_FKEY)
            for _ in range(3):                                      # every ordinary pass raises
                with pytest.raises(RuntimeError, match="synthetic ordinary sink failure"):
                    await svc.flush()
                clock.advance(1)
            assert await _wait_for(lambda: "family page" in sink.calls), sink.calls
        finally:
            await svc.stop_incident_delivery()
    run(go())
    assert sink.calls.count("family page") == 1 and svc.incidents.items == []
    assert any(it.event.body == "ordinary critical" for it in svc.outbox)


def test_b9_t2_the_incident_path_never_raises_into_the_ordinary_flush(tmp_path):
    clock, sink = _Clock(), _RaiseFor("family page")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    run(_sched(svc)._alert("critical", _FTITLE, "family page", key=_FKEY))
    svc.alert("critical", "Ordinary", "ordinary page", key="ord-1")
    run(svc.incidents.drain())                                     # the family sink raised: absorbed
    assert run(svc.flush()) == 1 and svc.outbox == []
    assert [it.event.body for it in svc.incidents.items] == ["family page"]
    assert svc.incidents._sinks_state["discord:risk"].attempts == 1


@pytest.mark.parametrize("ordinary_cap,queued", [(5, 3), (3, 3)], ids=["room", "ordinary_full"])
def test_b9_t3_fifty_family_pages_never_evict_an_ordinary_alert(tmp_path, ordinary_cap, queued, caplog):
    from stock_agent.incident_delivery import DEGRADED_FULL, DEGRADED_FULL_TEXT, DEGRADED_NOTICE_KEY, MAX_ITEMS
    clock = _Clock()
    sink = _Out(ok=False, status_code=500, error="x")
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.config.ALERT_OUTBOX_MAX_ITEMS = ordinary_cap
    for i in range(queued):
        svc.alert("warning", f"Ordinary {i}", f"ordinary {i}", key=f"ord-{i}")
    s = _sched(svc)
    with caplog.at_level("ERROR"):
        for i in range(50):
            run(s._alert("critical", _FTITLE, f"family page {i:02d}", key=f"probe-stop:sa-probe-{i:012d}"))
    ordinary = [it.event.body for it in svc.outbox if not (it.event.key or "").startswith(DEGRADED_NOTICE_KEY)]
    assert ordinary == [f"ordinary {i}" for i in range(queued)]               # none evicted
    assert [it.event.body for it in svc.incidents.items] == [f"family page {i:02d}" for i in range(MAX_ITEMS)]
    assert DEGRADED_FULL in svc.incidents.causes and not svc.incidents._acked      # B10 N7: a set
    # Test T-a / B12 R-N1 item 3: never withheld and never dependent on the ordinary queue:
    # this path's own fixed slot carries it, whatever the ordinary queue holds
    assert _owed(svc) == [DEGRADED_FULL_TEXT]
    assert any("degraded" in r.getMessage() for r in caplog.records)


def test_b9_t4_later_ordinary_criticals_never_evict_and_the_family_page_is_delivered(tmp_path):
    clock, sink = _Clock(), _Sink([False])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    svc.config.ALERT_OUTBOX_MAX_ITEMS = 2
    run(_sched(svc)._alert("critical", _FTITLE, "family page", key=_FKEY))
    run(svc.incidents.drain())
    for i in range(40):
        svc.alert("critical", f"Ordinary {i}", f"ordinary {i}", key=f"ord-{i}")
    assert [it.event.body for it in svc.incidents.items] == ["family page"]
    sink.results = [True]
    clock.advance(16)
    run(svc.incidents.drain())
    assert svc.incidents.items == [] and sink.calls.count("family page") == 2


def test_b9_t5_a_hanging_ordinary_sink_never_delays_the_incident_drain(tmp_path):
    import asyncio
    import time as _t
    clock, sink = _Clock(), _HangOrdinary([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)

    async def go():
        svc.start_incident_delivery()
        try:
            svc.alert("critical", "Ordinary", "ordinary page", key="ord-1")
            flush = asyncio.ensure_future(svc.flush())              # hangs on the ordinary send
            await asyncio.sleep(0.05)
            t0 = _t.monotonic()
            await _sched(svc)._alert("critical", _FTITLE, "family page", key=_FKEY)
            assert await _wait_for(lambda: svc.incidents.items == [], n=100)
            assert _t.monotonic() - t0 < 1.0
            assert not flush.done()                                 # the ordinary hang is unchanged
            flush.cancel()
            with pytest.raises(asyncio.CancelledError):
                await flush
        finally:
            await svc.stop_incident_delivery()
    run(go())
    assert sink.calls.count("family page") == 1


@pytest.mark.parametrize("key", ["sell-held:sa-0000000000000001", "write-interlock-transport"])
def test_b9_risk_scope_pinned_negatives_stay_on_the_ordinary_path(tmp_path, key):
    from stock_agent.probe_policy import is_incident_page_key
    assert is_incident_page_key(key) is False and is_incident_page_key("ibkr:" + key) is False
    svc = _svc2(tmp_path, _Sink([True]), _NoTg(), _Clock())
    svc.alert("critical", "Ordinary page", "ordinary body", key=key)
    assert svc.incidents.items == [] and [it.event.key for it in svc.outbox] == [key]
