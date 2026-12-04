"""B2, lead / Risk on the tester's dry run of the B2 draft (4 Dec): the probe stop grant's
binding (each field checked against an independent source BEFORE any grant is committed),
the stop's sink re-verifying the evidence bound into the grant, Stage 1 never arming on a
broker that cannot latch, and the durable HELD after a contended latch (bounded
re-attempt, read-back verified, "durable HOLD unverified" until then).

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import multiprocessing

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from stock_agent.probe_policy import probe_stop_cid
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401
from tests.test_ibkr_hold_all_writes import _crit, _latch, _probe, _stop_req

FIELDS = ["ref", "epoch", "gen", "order_id", "con_id", "exec_ids"]


def _binding(c):
    ev = c.probe_fill_evidence(c._probe_ref)
    b = {k: ev.get(k) for k in ("ref", "order_id", "con_id", "gen", "epoch")}
    b["exec_ids"] = list(ev.get("exec_ids") or ())
    return ev, b


def _wrong(field, v):
    return {"ref": "sa-probe-000000000009", "epoch": "e-0009", "gen": (v or 0) + 1, "order_id": (v or 0) + 1,
            "con_id": (v or 0) + 1, "exec_ids": ["0000e9"]}[field]


@pytest.mark.parametrize("field", FIELDS)
def test_b2_g1_each_wrong_binding_field_refuses_the_lane_and_latches(tmp_path, field):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ev, b = _binding(c)
            b[field] = _wrong(field, b[field] if field not in ("ref", "epoch", "exec_ids") else None)
            n = len(ib.placed)
            with pytest.raises(BrokerError, match="not bound"):
                with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                    pass
            assert _latch(c) is not None and len(ib.placed) == n
            with pytest.raises(BrokerError):
                await c.submit_order(_stop_req(probe_stop_cid(c._probe_ref)))
            assert len(ib.placed) == n
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("field", ["epoch", "gen", "order_id", "con_id", "exec_ids"])
def test_b2_g1_evidence_that_itself_disagrees_with_the_process_identity_grants_nothing(tmp_path, field):
    """The binding is derived from the evidence; if the evidence is wrong against this
    process's own identity (the epoch the probe was admitted in, the generation it went out
    on, the Trade's orderId / conId / execIds), the matching binding still refuses."""
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ev, b = _binding(c)
            real = c.probe_fill_evidence

            def skewed(ref):
                out = dict(real(ref))
                out[field] = _wrong(field, out[field] if field not in ("epoch", "exec_ids") else None)
                return out
            c.probe_fill_evidence = skewed
            b[field] = skewed(c._probe_ref)[field]
            n = len(ib.placed)
            with pytest.raises(BrokerError, match="not bound"):
                with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                    pass
            assert _latch(c) is not None and len(ib.placed) == n
        finally:
            await c.aclose()
    run(go())


def test_b2_g1_control_the_exact_binding_opens_the_lane_and_the_stop_goes_once(tmp_path):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ev, b = _binding(c)
            n = len(ib.placed)
            with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                await c.submit_order(_stop_req(probe_stop_cid(c._probe_ref)))
            assert len(ib.placed) == n + 1 and _latch(c) is None
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("change", ["second_fill", "price", "status"])
def test_b2_g2_evidence_changing_after_the_lane_opened_refuses_the_stop_at_its_sink(tmp_path, change):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            ev, b = _binding(c)
            n = len(ib.placed)
            with c.probe_stop_lane(c._probe_ref, stop_price=27.0, fill_price=ev["price"], binding=b):
                t = c._probe_trade
                if change == "second_fill":
                    ib.fill(t, 1, 30.0, "0000e2")
                elif change == "price":
                    t.fills[0].execution.price = 30.01
                else:
                    t.orderStatus.status = "Cancelled"
                with pytest.raises(BrokerError, match="not sent"):
                    await c.submit_order(_stop_req(probe_stop_cid(c._probe_ref)))
            assert len(ib.placed) == n and _latch(c) is not None
            assert c.probe_grant_rejected() is not None and c._probe_stop_grant is None
        finally:
            await c.aclose()
    run(go())


def test_b2_g2_engine_a_refused_lane_commits_no_grant_record(world, tmp_path, monkeypatch):
    import contextlib

    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)

    @contextlib.contextmanager
    def refusing(ref, **kw):
        raise BrokerError("guard", "IBKR probe stop lane: the grant is not bound to the probe's own fill; not sent")
        yield
    eng.broker.probe_stop_lane = refusing
    run(eng.run_ibkr_probe(_book))
    assert calls["held"], "the refusal did not latch every write first"
    assert eng._kv_get(eng.PROBE_GRANT_KEY + REF) is None, "a grant was committed for a refused lane"


def test_b2_g2_engine_control_an_accepted_lane_commits_the_grant_once(world, tmp_path, monkeypatch):
    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import REF, _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    run(eng.run_ibkr_probe(_book))
    rec = eng._kv_get(eng.PROBE_GRANT_KEY + REF)
    assert rec is not None and rec.get("state") == "granted"


def test_b2_g3_stage1_never_arms_on_a_broker_without_an_all_writes_hold(world, tmp_path, monkeypatch):
    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    prepared = []
    real = eng.broker.prepare_probe

    async def spy(**kw):
        prepared.append(1)
        return await real(**kw)
    eng.broker.prepare_probe = spy
    eng.broker.hold_all_writes = None
    assert run(eng.run_ibkr_probe(_book)) is None and prepared == []


def test_b2_g3_the_client_never_prepares_a_probe_without_a_durable_interlock(tmp_path):
    from tests.test_ibkr_probe_send import _armed, _quote

    async def go():
        ib, c = await _armed(tmp_path)
        try:
            c.orders.persistent = False                  # no write-interlock path
            got = await c.prepare_probe(quote=_quote(ib))
            assert got["req"] is None and "cannot latch" in got["reason"]
        finally:
            c.orders.persistent = True
            await c.aclose()
    run(go())


# ------------------------------------------------------- the durable HELD after contention

def _hold_mutex(path, ready, release):
    with wil.mutex(path, 1.0):
        ready.set()
        release.wait(20)


def test_b2_g4_a_contended_latch_pages_unverified_then_re_attempts_and_verifies(tmp_path):
    async def go():
        import asyncio

        ib, c = await _probe(tmp_path)
        path = wil.interlock_path(c.orders)
        seen = _crit(c)
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
        proc.start()
        try:
            assert ready.wait(20)
            c.LATCH_RETRY_S = 0.02
            c.hold_all_writes("synthetic proof failure")
            assert _latch(c) is not None and c._latch_durable is False
            exact = "Bot writes latched in this process; durable HOLD UNVERIFIED. Do not log in or take over under this receipt. Staffed broker route now."
            assert any(exact in body for _l, _t, body in seen), seen          # Risk's exact text
            assert not any("treat the bot as stopped" in body or "At IBKR" in body
                           for _l, _t, body in seen), seen                   # no inferred stop / login cue
            assert not wil.all_writes_held(wil.read_record(path)[0])        # not inferred
            release.set()
            proc.join(20)
            for _ in range(200):
                if c._latch_durable:
                    break
                await asyncio.sleep(0.02)
            assert c._latch_durable is True and wil.all_writes_held(wil.read_record(path)[0])
            assert any("durable HOLD verified" in body for _l, _t, body in seen)
        finally:
            release.set()
            proc.join(20)
            await c.aclose()
    run(go())


def test_b2_g4_the_re_attempt_never_writes_over_a_record_that_is_not_its_own(tmp_path):
    async def go():
        import asyncio

        ib, c = await _probe(tmp_path)
        path = wil.interlock_path(c.orders)
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        proc = ctx.Process(target=_hold_mutex, args=(path, ready, release))
        proc.start()
        try:
            assert ready.wait(20)
            c.LATCH_RETRY_S = 0.02
            c.hold_all_writes("synthetic proof failure")
            c._interlock_nonce = "0000000000000000"          # ownership no longer exact
            release.set()
            proc.join(20)
            await asyncio.sleep(0.3)
            assert c._latch_durable is False and not wil.all_writes_held(wil.read_record(path)[0])
            c._latch_retry_left = 0
        finally:
            release.set()
            proc.join(20)
            await c.aclose()
    run(go())


def test_b2_g4_the_re_attempt_is_bounded(tmp_path):
    async def go():
        ib, c = await _probe(tmp_path)
        try:
            c._all_writes_latch, c._latch_durable, c._latch_retry_left = "x", False, 2
            c._interlock_nonce = "0000000000000000"
            assert [c._retry_durable_hold() for _ in range(4)] == [False] * 4 and c._latch_retry_left == 0
        finally:
            await c.aclose()
    run(go())
