"""Risk BLOCK on da18184 (lead-binding, 4 Dec 2026): da1 (1)-(3) and rulings R1, R2, R4.

- da1 (1): a durable proof-in-progress record before the first broker evidence request; a
  cancel or close after it = durable HELD at once; a start that finds it holds.
- da1 (2): start A (cleared_bootstrap) needs the marker read_only, start B (clean) needs
  write mode, both re-read synchronously right before the RUNNING CAS.
- da1 (3): only a typed transport failure of the connect itself (refused / timeout) leaves
  the record unchanged; any other exception, or no live socket, is durable HELD.
- R1: after the probe, any connection loss holds every write (cancels too), the strict stop
  coverage is void at once, and a READ-ONLY monitor re-verifies on the new generation in
  and out of RTH (the durable proof KV never short-circuits it).
- R2: Stage 1 makes no order-shaped option socket call (no whatIfOrderAsync).
- R4: every IB event the proofs rely on attached at connect, else held + page, no arm.
Synthetic data only (U0000001, round prices, 0000-padded ids).
"""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import write_interlock as wil
from tests.ibkr_mini_fake import Event
from tests.test_ibkr_bootstrap_interlock import DB, _boot, _epoch, _rec, dress  # noqa: F401
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker, req, run  # noqa: F401


def _p(data):
    return data / (DB + ".write-interlock")


def _cleared(tmp_path, dress):  # noqa: F811 - the fixture
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    assert _rec(_p(data))["state"] == wil.CLEARED
    return data


def _crit(seen):
    return [x for x in seen if x[0] == "critical"]


async def _close(c):
    await c.aclose()
    c.orders.close()


# ================================================================ da1 (1): the proof tripwire

@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_da1_1_a_cancel_after_the_first_evidence_request_is_durable_held(tmp_path, dress):
    data = _cleared(tmp_path, dress)
    gate = {}

    def tweak(ib):
        async def blocked():
            gate["in"].set()
            await asyncio.Event().wait()
        ib.reqPositionsAsync = blocked

    async def go():
        gate["in"] = asyncio.Event()
        task = asyncio.ensure_future(_boot(data, tweak=tweak, must_connect=False))
        await asyncio.wait_for(gate["in"].wait(), 10)
        assert _rec(_p(data)).get("proof_started")              # written BEFORE the request
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(go())
    assert _rec(_p(data))["state"] == wil.HELD


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_da1_1_a_start_that_finds_a_proof_in_progress_holds(tmp_path, dress):
    """A SIGKILL after the tripwire leaves {state: cleared_bootstrap, proof_started}."""
    data = _cleared(tmp_path, dress)
    rec = _rec(_p(data))
    wil.cas(_p(data), rec["nonce"], rec["state"], expect=rec["state"], proof_started="2026-01-05T15:00:00+00:00")

    async def go():
        ib, c, seen = await _boot(data, must_connect=False)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            assert any("never finished" in body for _l, _t, body in _crit(seen)), seen
            with pytest.raises(BrokerError):
                c._order_gate("submit")
        finally:
            await _close(c)
    run(go())


# ================================================================ da1 (2): the phase mode at the CAS

@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_da1_2_start_a_on_a_write_enabled_marker_holds(tmp_path, dress):
    data = _cleared(tmp_path, dress)

    async def go():
        ib, c, seen = await _boot(data, marker="write_enabled\n", must_connect=False)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            assert "read_only" in _rec(_p(data))["why"]
        finally:
            await _close(c)
    run(go())


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_da1_2_a_marker_flip_during_the_proof_holds(tmp_path, dress):
    data = _cleared(tmp_path, dress)

    def tweak(ib):
        orig = ib.reqExecutionsAsync

        async def flip(*a, **k):
            Path(_MARKER["path"]).write_text("write_enabled\n")   # A -> write mode mid-proof
            return await orig(*a, **k)
        ib.reqExecutionsAsync = flip

    async def go():
        ib, c, seen = await _boot(data, tweak=tweak, must_connect=False)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            assert _crit(seen)
        finally:
            await _close(c)
    run(go())


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_da1_2_start_a_read_only_arms_then_b_needs_write_mode(tmp_path, dress):
    data = _cleared(tmp_path, dress)

    async def a():
        ib, c, _s = await _boot(data)                          # harness: read_only on A
        try:
            assert c._interlock_armed and _rec(_p(data))["state"] == wil.RUNNING
        finally:
            await _close(c)
    run(a())
    assert _rec(_p(data))["state"] == wil.CLEAN

    async def b():
        ib, c, _s = await _boot(data, marker="read_only\n", must_connect=False)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            assert "write mode" in _rec(_p(data))["why"]
        finally:
            await _close(c)
    run(b())


# ================================================================ da1 (3): typed transport failures

@pytest.mark.parametrize("exc,kind", [
    (ConnectionRefusedError("refused (test)"), "transport"),
    (TimeoutError("timeout (test)"), "transport"),
    (OSError(errno.EHOSTUNREACH, "no route (test)"), "transport"),
    (OSError(errno.ENETUNREACH, "net down (test)"), "transport"),
    (OSError(errno.ECONNREFUSED, "refused (test)"), "transport"),
    (PermissionError(errno.EPERM, "not permitted (test)"), "other"),
    (OSError(errno.EPERM, "not permitted (test)"), "other"),
    (ValueError("bad (test)"), "other"),
    (RuntimeError("sdk (test)"), "other"),
    (KeyError("parse (test)"), "other"),
])
def test_da1_3_only_a_known_refusal_or_timeout_is_transport(exc, kind):
    from stock_agent.ibkr.session import transport_kind

    assert transport_kind(exc) == kind


@pytest.mark.real_interlock
@pytest.mark.real_admission
@pytest.mark.parametrize("how", ["refused", "value_error", "no_socket"])
def test_da1_3_the_record_survives_only_a_typed_transport_failure(tmp_path, dress, how):
    data = _cleared(tmp_path, dress)
    before = _p(data).read_bytes()

    def tweak(ib):
        async def fail(*a, **k):
            if how == "refused":
                raise ConnectionRefusedError("refused (test)")
            if how == "value_error":
                raise ValueError("bad handshake (test)")
            return None                                         # returned without a live socket
        ib.connectAsync = fail

    async def go():
        ib, c, seen = await _boot(data, tweak=tweak, must_connect=False)
        try:
            assert not c._interlock_armed
            if how == "refused":
                assert _p(data).read_bytes() == before
            else:
                assert _rec(_p(data))["state"] == wil.HELD and _crit(seen)
        finally:
            await _close(c)
    run(go())


# ================================================================ R1: post-probe connection loss

async def _probe_with_stop(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe

    from stock_agent.probe_policy import probe_stop_cid

    ib, c = await _filled_probe(tmp_path)
    from tests._probe_grant import grant_lane
    with grant_lane(c, c._probe_ref, 27.0):   # unit P: the lane, its grant, the bound id
        bo = await c.submit_order(req(side="sell", qty=1, type="stop", stop_price=27.0, time_in_force="gtc",
                                      position_intent="sell_to_close", client_order_id=probe_stop_cid(c._probe_ref)))
    assert await c.verify_probe_stop("SPYX", 27) is None
    return ib, c, bo


@pytest.mark.parametrize("how", ["1100_1102", "socket_drop"])
def test_r1_after_the_probe_a_connection_loss_holds_every_write_incl_cancel(tmp_path, how):
    async def go():
        ib, c, bo = await _probe_with_stop(tmp_path)
        assert c.post_probe_held is None
        placed, cancelled = len(ib.placed), len(ib.cancelled)
        if how == "1100_1102":
            ib.errorEvent.emit(-1, 1100, "connectivity lost (synthetic)", None)
            await asyncio.sleep(0)
            assert await c.verify_probe_stop("SPYX", 27) is not None      # coverage void at once
            ib.errorEvent.emit(-1, 1102, "connectivity restored (synthetic)", None)
            await asyncio.sleep(0)
        else:
            ib.disconnect()
            await asyncio.sleep(0)
            assert await c.verify_probe_stop("SPYX", 27) is not None
        await c.connect()
        try:
            assert c.post_probe_held
            for op in ("submit", "stop", "replace", "cancel"):
                with pytest.raises(BrokerError):
                    c._order_gate(op)
            with pytest.raises(BrokerError):
                await c.replace_order(bo.id, stop_price=26.0)
            with pytest.raises(BrokerError):
                await c.cancel_order(bo.id)
            assert len(ib.placed) == placed and len(ib.cancelled) == cancelled
        finally:
            await c.aclose()
    run(go())


def test_r1_before_the_probe_nothing_is_post_probe_held(tmp_path):
    from tests.test_ibkr_probe_send import _armed

    async def go():
        ib, c = await _armed(tmp_path)
        try:
            ib.disconnect()
            await asyncio.sleep(0)
            await c.connect()
            assert c.post_probe_held is None
        finally:
            await c.aclose()
    run(go())


def _engine(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import _book, _setup

    eng, calls = _setup(world, tmp_path, monkeypatch)
    eng.broker.ready, eng.broker.connection_generation = True, 4
    assert run(eng.run_ibkr_probe(_book)).filled_qty == 1
    assert calls["verify"] == ["SPYX"] and eng.unproven_probes() == []
    writes = []
    for name in ("submit_order", "cancel_order", "replace_order"):
        def rec(*a, _n=name, **k):
            writes.append(_n)
            raise AssertionError(f"{_n} during a read-only stop re-check")
        monkeypatch.setattr(eng.broker, name, rec, raising=False)
    return eng, calls, writes


@pytest.mark.parametrize("proof", ["good", "missing", "unverifiable", "changed"])
def test_r1_a_new_generation_re_verifies_the_stop_read_only(world, tmp_path, monkeypatch, proof):
    eng, calls, writes = _engine(world, tmp_path, monkeypatch)
    world.clock.set_et(2026, 11, 23, 20, 0)                       # out of RTH
    crit0 = len([1 for s, _t, _b in eng.alerts if s == "critical"])
    calls["proof"] = {"good": "", "missing": "0 working SELL order(s)", "unverifiable": "could not be verified",
                      "changed": "the stop price 26 is not the recorded 27"}[proof]
    eng.broker.connection_generation = 5
    assert eng.unproven_probes() != []                            # the KV is no proof on a new epoch
    run(eng.recheck_probe_stops())
    assert calls["verify"] == ["SPYX", "SPYX"] and writes == []
    crit = len([1 for s, _t, _b in eng.alerts if s == "critical"])
    if proof == "good":
        assert crit == crit0 and eng.unproven_probes() == []
    else:
        assert crit > crit0 and calls["freeze"] and eng.unproven_probes() != []


def test_r1_same_generation_is_not_re_read(world, tmp_path, monkeypatch):
    eng, calls, writes = _engine(world, tmp_path, monkeypatch)
    run(eng.recheck_probe_stops())
    assert calls["verify"] == ["SPYX"] and writes == []


def test_r1_the_scheduler_monitor_runs_per_generation_event_and_60s_whatever_rth_or_writable(monkeypatch):
    """Risk (c) on e5d4bce: no memoised pass for the whole generation. Re-check on each new
    ready generation, when the broker's event mark moved, and at least every 60 s."""
    import time as systime

    from stock_agent.scheduler import StockAgentScheduler

    seen, alerts = [], []
    clock = {"t": 1000.0}
    monkeypatch.setattr(systime, "monotonic", lambda: clock["t"])

    async def recheck(refresh=False):
        seen.append((fake.gen, refresh))

    async def alert(*a, **k):
        alerts.append(a)

    fake = SimpleNamespace(gen=7, _shutdown=False, _probe_monitor_generation=None, _probe_monitor_at=None,
                           _probe_monitor_mark=None, PROBE_MONITOR_REFRESH_S=60.0, mark=0,
                           engine=SimpleNamespace(recheck_probe_stops=recheck), _alert=alert)
    fake.broker = SimpleNamespace(post_probe_hold_reason=None, probe_event_mark=lambda: fake.mark)
    fake._probe_monitor_invalidate = lambda why: StockAgentScheduler._probe_monitor_invalidate(fake, why)
    fake._session_broker = lambda: True
    fake._broker_read_generation = lambda: fake.gen               # ready; writable is NOT consulted
    mon = StockAgentScheduler._monitor_probe_stops
    run(mon(fake))
    run(mon(fake))                                                # same gen, no event, < 60 s: no read
    assert seen == [(7, True)]
    clock["t"] += 61
    run(mon(fake))                                                # same gen, 61 s later: re-read
    fake.mark = 1
    run(mon(fake))                                                # an order/fill/position event: early
    fake.gen = 8
    run(mon(fake))
    assert seen == [(7, True)] * 3 + [(8, True)] and alerts == []

    async def boom(refresh=False):
        raise TimeoutError("no answer (test)")
    fake.engine.recheck_probe_stops, fake.gen = boom, 9
    run(mon(fake))
    assert alerts and alerts[0][0] == "critical"


# ================================================================ R2: no option previews at Stage 1

def test_r2_stage_1_option_previews_never_reach_the_socket(monkeypatch):
    from stock_agent.ibkr import options_exec_ibkr as ox

    monkeypatch.setattr(entry_fence, "STAGE_CAP", 1)
    sent = []

    class IB:
        def whatIfOrderAsync(self, *a):
            sent.append(a)
            raise AssertionError("whatIfOrderAsync at Stage 1")

    me = SimpleNamespace(ib=IB())

    async def go():
        verdict, _code, why = await ox.IbkrOptions._what_if_permission(me, {"legs": []})
        assert verdict == ox.PENDING and "off" in why
        with pytest.raises(BrokerError):
            await ox.IbkrOptions.what_if(me, {"legs": []})
    run(go())
    assert sent == []
    monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
    # intentional contract change (risk on bca40e6 (3)): previews are off at every stage now
    assert "not available in this release" in (ox.option_preview_off() or "")


# ================================================================ R4: relied-on events attached

@pytest.mark.real_interlock
@pytest.mark.real_admission
@pytest.mark.parametrize("name", ["openOrderEvent", "orderStatusEvent", "execDetailsEvent", "commissionReportEvent",
                                  "positionEvent", "updatePortfolioEvent", "errorEvent", "disconnectedEvent"])
def test_r4_an_unattached_proof_event_holds_and_pages(tmp_path, dress, name):
    data = _cleared(tmp_path, dress)

    async def go():
        ib, c, seen = await _boot(data, tweak=lambda ib: setattr(ib, name, Event()), must_connect=False)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            assert name in _rec(_p(data))["why"] and _crit(seen)
            with pytest.raises(BrokerError):
                c._order_gate("submit")
            assert ib.placed == []
        finally:
            await _close(c)
    run(go())
