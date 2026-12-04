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
