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
    return AlertService(cfg, discord=sink, telegram=_NoTg(), outbox_path=tmp_path / "outbox.json", clock=clock)


def _sched(svc):
    """The REAL Scheduler._alert / _queue_ledger_alert on a minimal holder."""
    from stock_agent.scheduler import StockAgentScheduler as Scheduler
    s = types.SimpleNamespace(_last_issue={}, alerts=svc, _pending_ledger_alerts=set())
    s._alert = types.MethodType(Scheduler._alert, s)
    s._queue_ledger_alert = types.MethodType(Scheduler._queue_ledger_alert, s)
    return s


async def _flush(svc):
    try:
        await svc.flush()
    except RuntimeError:
        pass                                  # a raising sink: the item stays queued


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
    clock.advance(1)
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
    assert len([it for it in svc.outbox if (it.event.key or "").startswith("probe-hold:")]) == 1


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
        assert [it.event.body for it in svc.outbox if it.event.key == key] == ["body one", "body two"]
        assert key not in svc.active_keys


def test_b7_4_control_other_alerts_keep_their_throttle(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    s = _sched(svc)
    run(s._alert("critical", "Broker unavailable during monitoring", "one", key="monitor-broker"))
    run(s._alert("critical", "Broker unavailable during monitoring", "two", key="monitor-broker"))
    assert [it.event.body for it in svc.outbox] == ["one"] and "monitor-broker" in s._last_issue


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
    clock.advance(1)
    run(_flush(svc))
    assert sink.calls[-1].endswith("durable HOLD verified"), sink.calls
    for _ in range(5):                                    # identical after its True ack: once
        ss._say("critical", "IBKR: every write held", "held; durable HOLD verified", key)
        clock.advance(1)
        run(_flush(svc))
    assert sink.calls.count("held; durable HOLD verified") == 1, sink.calls
    assert key not in ss._marker_alerted


def test_b7_4_control_other_session_pages_stay_one_shot(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc(tmp_path, sink, clock)
    ss = _session(_sched(svc))
    ss._say("critical", "IBKR orders DB", "one", "orders-db")
    ss._say("critical", "IBKR orders DB", "two", "orders-db")
    assert [it.event.body for it in svc.outbox] == ["one"]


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


def _svc2(tmp_path, sink, tg, clock):
    from stock_agent.alerts import AlertService
    from stock_agent.config import Config
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    return AlertService(cfg, discord=sink, telegram=tg, outbox_path=tmp_path / "outbox.json", clock=clock)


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
    assert not svc.__dict__.get("_incident_acked") and not svc.__dict__.get("_incident_page_sent")
    assert [it.event.key for it in svc.outbox] == [_FKEY]   # still queued: not delivered
    clock.advance(3600)
    run(_flush(svc))
    assert len(sink.calls) == 2                            # it reaches the sink again


def test_b8_d2_a_truthy_non_bool_telegram_result_is_not_an_ack(tmp_path):
    clock, tg = _Clock(), _Tg([1])
    svc = _svc2(tmp_path, _NoDiscord([True]), tg, clock)
    _passes(svc, clock, n=1)
    assert not svc.__dict__.get("_incident_page_sent")
    assert [it.event.key for it in svc.outbox] == [_FKEY]


def test_b8_d2_control_exactly_true_is_an_ack(tmp_path):
    clock, sink = _Clock(), _Sink([True])
    svc = _svc2(tmp_path, sink, _NoTg(), clock)
    _passes(svc, clock, n=5)
    assert len(sink.calls) == 1 and svc.outbox == []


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
    assert "second page" in sink.calls and "third page" in sink.calls, sink.calls
    left = [it.event.body for it in svc.outbox]
    assert left == ["first page"], left                    # the delivered ones were removed
    saved = json.loads((tmp_path / "outbox.json").read_text())
    items = saved if isinstance(saved, list) else saved.get("outbox", saved.get("items", []))
    assert len(items) == 1 and items[0].get("attempts") == 1, saved      # persisted with backoff
    run(_flush(svc))
    assert sink.calls.count("first page") == 1             # backing off: not due again yet


@pytest.mark.parametrize("bad", [False, None])
def test_b8_d1_one_sink_acked_the_other_not_keeps_the_incident(tmp_path, bad):
    clock, sink, tg = _Clock(), _Sink([True]), _Tg([bad, bad, True])
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock, n=5)
    assert [it.event.key for it in svc.outbox] == [_FKEY]          # not discarded half-acked
    assert not svc.__dict__.get("_incident_page_sent")
    assert len(tg.calls) == 1                                      # backing off
    for _ in range(2):                                             # False again, then exactly True
        clock.advance(3600)
        run(_flush(svc))
    assert len(tg.calls) == 3
    assert svc.outbox == [] and svc.__dict__.get("_incident_page_sent")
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
    assert [it.event.key for it in svc.outbox] == [_FKEY]
    assert 2 <= len(sink.calls) <= 10, len(sink.calls)


def test_b8_d2_ordinary_alerts_keep_truthy_acks(tmp_path):
    clock, sink, tg = _Clock(), _Sink([1]), _Tg([1])
    svc = _svc2(tmp_path, sink, tg, clock)
    svc.alert("critical", "Ordinary", "legacy body", key="ordinary-key")
    run(_flush(svc))
    assert svc.outbox == [] and len(sink.calls) == 1               # legacy truthiness unchanged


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
        t1 = asyncio.ensure_future(svc.flush())
        t2 = asyncio.ensure_future(svc.flush())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sink.gate.set()
        await asyncio.gather(t1, t2)
        await svc.flush()
    run(go())
    assert sink.calls == ["one page"], sink.calls
    assert svc.outbox == []


# ================================================================ B8 T1 (tester on B7): key inventory

_CALLS = {"_alert", "alert", "_say", "_alert_once", "_queue_ledger_alert", "alert_and_flush", "block_entries"}

# reviewed: probe- / hold-looking page keys that are NOT probe-stop / probe-hold / all-writes /
# interlock pages (a new key must be added to the family or here, with a reason)
_NOT_FAMILY = {
    "probe-failed:X": "engine probe lifecycle (ledger / submit failure), not a stop or hold page",
    "probe-finish:X": "engine probe lifecycle",
    "probe-ledger:X": "engine probe lifecycle",
    "probe-missing:X": "engine probe lifecycle",
    "probe-open:X": "engine probe lifecycle",
    "probe-late:X": "client: the probe was recorded but not sent (one-shot record)",
    "sell-held:X": "client: one symbol's own SELL held (an entry block), not an all-writes hold",
    "write-interlock-transport": "warning, not a critical hold page",
    "ibkr-operator:hold-all-writes:X": "operator CLI confirmation: a unique timestamped key, never throttled",
    "opt-credit-probe-X": "options desk credit probe, not the IBKR stage-1 probe",
    "opt-credit-probe-unverified-X": "options desk credit probe",
    "ibkr-probe-filled:X": "info",
    "ibkr-probe-send": "the probe SEND failed (the monitor pages its stop separately)",
}


def _lit(n):
    import ast
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "X" for v in n.values)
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
            if k:
                out.setdefault(k, p.name)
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
    svc2 = _svc2(tmp_path, sink, _NoTg(), clock)            # a restart reloads the outbox
    assert len(svc2.outbox) == 1
    _session(_sched(svc2))._say("critical", "IBKR: every write held", "held body", "all-writes-held")
    assert len(svc2.outbox) == 1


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
    assert len(svc.outbox) == 1


@pytest.mark.parametrize("bad", [False, None, "raise"])
def test_b8_a_failing_discord_never_starves_the_telegram_mirror(tmp_path, bad):
    clock, sink, tg = _Clock(), _Sink([bad]), _Tg([True])
    svc = _svc2(tmp_path, sink, tg, clock)
    _passes(svc, clock)
    assert len(tg.calls) == 1, len(tg.calls)              # delivered there once (exactly True)
    assert 2 <= len(sink.calls) <= 10                     # Discord still retried, backing off
    assert len(svc.outbox) == 1                           # not discarded without the Discord ack


def test_b8_d3_a_raising_telegram_family_page_is_surfaced_only_after_the_pass(tmp_path):
    clock, tg = _Clock(), _Tg(["raise"])
    sink = _NoDiscord([True])
    svc = _svc2(tmp_path, sink, tg, clock)
    s = _sched(svc)
    run(s._alert("critical", _FTITLE, "first page", key=_FKEY))
    svc.alert("critical", "Ordinary", "ordinary page", key="ordinary-key", mirror_telegram=False)
    sink.token = "synthetic"                               # the ordinary page goes to Discord

    with pytest.raises(RuntimeError, match="synthetic telegram failure"):
        run(svc.flush())
    assert "ordinary page" in sink.calls                   # the rest of the pass still drained
    assert [it.event.body for it in svc.outbox] == ["first page"]
    assert svc.outbox[0].attempts == 1                     # backing off, persisted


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
    body = [it.event.body for it in svc.outbox if it.event.key == "ibkr-post-probe-held"]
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
        assert svc.outbox == []                                     # every configured sink acked
    else:
        assert [it.event.key for it in svc.outbox] == [_FKEY]       # never discarded half-acked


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
    assert [it.event.body for it in svc.outbox] == ["family page"]
    saved = json.loads((tmp_path / "outbox.json").read_text())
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
        t1, t2 = asyncio.ensure_future(svc.flush()), asyncio.ensure_future(svc.flush())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sink.gate.set()
        await asyncio.gather(t1, t2)
    run(go())
    assert sink.calls == ["one page"], sink.calls
