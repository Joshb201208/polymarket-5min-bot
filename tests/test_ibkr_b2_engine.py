"""B2 on 39a8d78: strict-B re-read (item 3, inherited from 21bd211), own cancel (item 6),
the post-probe close (lead RULING), the engine's q7b exclusions, and the sink's admission
inventory twin against a REAL inventory (lead on the tester dry run (2)), plus proof that
the admission shim is test-only.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_bootstrap_interlock import dress  # noqa: F401
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker, req, run  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def _latch(c):
    return getattr(c, "_all_writes_latch", None)


# ------------------------------------------------------- item 3: strict-B re-read

async def _pending_stop(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    ib, c = await _filled_probe(tmp_path)
    c.PROBE_STOP_WAIT_S, c.PROBE_STOP_POLL_S = 0.3, 0.01
    s = await _stop(c)
    # the exact initial PendingSubmit: the SDK-local first state, one log entry, no server
    # status callback recorded for it (the fake acks on place; undo that ack here)
    s.orderStatus.status = "PendingSubmit"
    del s.log[1:]
    for k in [k for k in c._raw if k in (("o", int(s.order.clientId), int(s.order.orderId)),
                                         ("p", int(s.order.permId or 0)))]:
        del c._raw[k]
    reads = []
    real = c._probe_stop_proof

    async def counted(*a, **k):
        reads.append(1)
        return await real(*a, **k)
    c._probe_stop_proof = counted
    return ib, c, s, reads


def _flip_later(ib, s, after=0.05):
    asyncio.get_running_loop().call_later(after, lambda: ib.status(s, "Submitted", filled=0))


def test_b2_3_control_only_an_exact_initial_pending_submit_is_re_read_and_then_proven(tmp_path):
    async def go():
        ib, c, s, reads = await _pending_stop(tmp_path)
        try:
            _flip_later(ib, s)
            assert await c.verify_probe_stop("SPYX", 27) is None
            assert len(reads) >= 2
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("how", ["api_pending", "raw_pending", "raw_cancelled", "foreign_sell", "exception"])
def test_b2_3_anything_but_the_exact_initial_pending_submit_is_never_re_read(tmp_path, how):
    async def go():
        ib, c, s, reads = await _pending_stop(tmp_path)
        try:
            if how == "api_pending":
                s.orderStatus.status = "ApiPending"
            elif how == "raw_pending":
                ib.status(s, "PendingSubmit", filled=0)            # a server callback: not initial
            elif how == "raw_cancelled":
                c._raw[("o", int(s.order.clientId), int(s.order.orderId))] = {"status": "Cancelled"}
            elif how == "foreign_sell":
                from tests.test_ibkr_entry_fence import SPYX_CON
                from tests.test_ibkr_equity import LIVE
                f = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, aux=20.0, client_id=99, order_id=990,
                                   ref="manual-0001")
                f.contract.conId = SPYX_CON
                f.order.account = LIVE
            else:
                real = c._probe_stop_proof

                async def boom(*a, **k):
                    reads.append(1)
                    if len(reads) == 1:
                        raise RuntimeError("synthetic read failure")
                    return await real(*a, **k)
                c._probe_stop_proof = boom
            _flip_later(ib, s, 0.02)
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and len(reads) == 1, (why, len(reads))
        finally:
            await c.aclose()
    run(go())


def test_b2_3_one_original_deadline_and_the_reason_is_never_masked(tmp_path):
    async def go():
        ib, c, s, reads = await _pending_stop(tmp_path)
        try:
            t0 = time.monotonic()
            why = await c.verify_probe_stop("SPYX", 27)
            el = time.monotonic() - t0
            assert why is not None and "PendingSubmit" in why
            assert el < c.PROBE_STOP_WAIT_S + 0.25 and len(reads) >= 2
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- item 6: own cancel

@pytest.mark.parametrize("state", ["fault", "bootstrap", "missing", "corrupt"])
def test_b2_6_own_cancel_is_refused_unless_the_record_is_exactly_ordinary_held_or_own_running(tmp_path, state):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        try:
            bo = await c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-0001"))
            path = wil.interlock_path(c.orders)
            with wil.mutex(path):
                rec, _ = wil.read_record(path)
                if state == "fault":
                    wil.cas(path, rec["nonce"], wil.FAULT, expect=rec["state"], prior=rec["state"])
                elif state == "bootstrap":
                    wil.cas(path, rec["nonce"], wil.CLEARED, expect=rec["state"], prior=rec["state"])
                elif state == "missing":
                    path.unlink()
                else:
                    path.write_bytes(b"{corrupt")
            k = len(ib.cancelled)
            with pytest.raises(BrokerError):
                await c.cancel_order(bo.id)
            assert len(ib.cancelled) == k
        finally:
            await c.aclose()
    run(go())


def test_b2_6_control_own_cancel_goes_under_this_processes_own_running_record(tmp_path):
    from tests.test_ibkr_probe_send import _client

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        try:
            bo = await c.submit_order(req(qty=1, limit_price=30, client_order_id="sa-0001"))
            k = len(ib.cancelled)
            await c.cancel_order(bo.id)
            assert len(ib.cancelled) == k + 1 and _latch(c) is None
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------- lead RULING: post-probe close

@pytest.mark.parametrize("proven", [True, False])
def test_b2_close_after_a_probe_is_held_never_clean_and_says_proven_or_unproved(tmp_path, proven):
    from tests.test_ibkr_probe_stop_proof import _filled_probe, _stop

    async def go():
        ib, c = await _filled_probe(tmp_path)
        path = wil.interlock_path(c.orders)
        await _stop(c)
        if proven:
            assert await c.verify_probe_stop("SPYX", 27) is None
        await c.aclose()
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and rec.get("post_probe")
        assert rec.get("post_probe_proof") == ("proven" if proven else "unproved")
    run(go())


# ------------------------------------------------------- q7b: the engine's exclusions

def _engine_after_probe(world, tmp_path, monkeypatch):
    from tests.test_ibkr_hold_all_writes import _engine
    from tests.test_ibkr_probe_lifecycle import _book

    eng, calls = _engine(world, tmp_path, monkeypatch)
    assert run(eng.run_ibkr_probe(_book)).filled_qty == 1
    writes = []
    for name in ("submit_order", "cancel_order", "replace_order"):
        real = getattr(eng.broker, name, None)
        if real is None:
            continue

        def rec(*a, _n=name, _r=real, **k):
            writes.append(_n)
            return _r(*a, **k)
        setattr(eng.broker, name, rec)
    seen = []
    real_alert = eng.alert

    async def alert(level, title, body, **kw):
        seen.append(body)
        return await real_alert(level, title, body, **kw)
    eng.alert = alert
    return eng, calls, writes, seen


def _exact_body(seen):
    return [b for b in seen if b.startswith("Probe BUY ") and "All bot writes held." in b
            and "Staffed broker intervention required now." in b
            and "This receipt grants no login, takeover, or trade authority." in b]


def test_b2_q7b_no_bot_exit_after_the_probe_hold_first_and_the_exact_page(world, tmp_path, monkeypatch):
    eng, calls, writes, seen = _engine_after_probe(world, tmp_path, monkeypatch)
    n_held = len(calls["held"])
    from tests.exec_helpers import enqueue

    it = enqueue(eng, "SPYX", "sell", rule="model")
    run(eng.exit(it))
    assert writes == [] and len(calls["held"]) > n_held and _exact_body(seen), seen


def test_b2_q7b_no_bot_cancel_after_the_probe(world, tmp_path, monkeypatch):
    eng, calls, writes, seen = _engine_after_probe(world, tmp_path, monkeypatch)
    o = next(o for o in run(eng.broker.list_orders()) if not o.is_terminal)
    with pytest.raises(BrokerError, match="cancels nothing"):
        run(eng._cancel_confirm(o))
    assert writes == [] and calls["held"] and _exact_body(seen)


def test_b2_q7b_no_hard_stop_exit_intent_after_the_probe(world, tmp_path, monkeypatch):
    eng, calls, writes, seen = _engine_after_probe(world, tmp_path, monkeypatch)
    n = len(calls["held"])
    eng._enqueue_hard_stop("SPYX", None)
    assert len(calls["held"]) > n and writes == []


# ------------------------------------------------------- the sink's inventory twin, real

def _real_inventory_client(tmp_path, dress):
    from tests.test_ibkr_bootstrap_interlock import _boot, _epoch

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    return data, _boot


@pytest.mark.real_admission
@pytest.mark.parametrize("how", ["same", "generation", "event", "stale"])
def test_b2_inventory_now_on_a_real_inventory(tmp_path, dress, how):
    from tests.test_ibkr_bootstrap_interlock import _boot, _epoch

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def go():
        ib, c, _seen = await _boot(data)
        try:
            assert c._interlock_armed
            cur, why = await c._probe_current_proof()
            assert why is None and cur is not None and not cur.get("fixture"), why
            gen = c.session.connection_generation
            lane = {"current": cur}
            if how == "generation":
                gen += 1
            elif how == "event":
                c._coherence_bump = getattr(c, "_coherence_bump", 0)
                inv = cur["inv"]
                inv["coherence"] = list(inv["coherence"])[:-1] + ["moved"]
            elif how == "stale":
                cur["inv"]["t0_mono"] = float(cur["inv"]["t0_mono"]) - 3600
            got = c._probe_inventory_now(lane, gen)
            assert (got is None) is (how == "same"), got
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_b2_the_admission_shim_is_test_only_and_unreachable_from_production():
    """No production module imports the tests package or the shim, and the shim is only
    installed by tests/conftest.py (the production IbkrClient methods are the originals
    whenever the shim is not installed)."""
    hits = []
    for p in (ROOT / "stock_agent").rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        if "ibkr_admission_shim" in text or "from tests" in text or "import tests" in text:
            hits.append(str(p.relative_to(ROOT)))
    assert hits == [], hits
    conf = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "from tests.ibkr_admission_shim import install" in conf


@pytest.mark.real_admission
def test_b2_under_real_admission_the_client_methods_are_the_originals():
    from stock_agent.ibkr import client as cl

    for name in ("_arm_interlock", "_probe_current_proof", "_probe_current_check", "_probe_inventory_now"):
        fn = getattr(cl.IbkrClient, name)
        assert fn.__module__ == "stock_agent.ibkr.client" and fn.__qualname__ == f"IbkrClient.{name}", name


def test_b2_make_broker_ibkr_builds_the_production_client_class():
    import inspect

    from stock_agent import broker as b

    src = inspect.getsource(b)
    assert "ibkr_admission_shim" not in src and "tests." not in src
