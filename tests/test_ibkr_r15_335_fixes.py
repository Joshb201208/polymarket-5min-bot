"""Risk + lead BLOCK on 335cbf1 (binding, 4 Dec 2026), risk pre-ruling and addendum,
security S1/S2/S3.

- (1) the post-probe all-writes hold survives a restart: a NEW IbkrClient on the same
  persisted store and journal holds every write (own cancels and the U3 Inactive cancel
  too) when the record says post_probe, the probe ticket was consumed (process death at
  every kill point after the durable consume), or the orders DB is behind its high-water.
  Consumption is durable (SQLite synchronous=FULL commit) before the possibly-sent mark
  and the socket call. Before the consume nothing is held.
- (2) verify_probe_flat is an exact attributed proof: NaN / inf / mixed-sign / several /
  negative rows, a stray order of the symbol, no closing SELL, a non-terminal stop, a
  Cancelled/0 stop next to a full SELL (paged) and the wrong probe are all NOT flat.
- (3) a monitor re-check that times out, fails or is cancelled revokes the stored proof
  (KV failed + freeze), before a cancellation propagates.
- (4) the event mark is the one from BEFORE the proof; a generation change during the
  proof discards the result; a stop proof older than 60 s is no proof.
- S1: a second API handshake in one pending admission sends nothing and holds.
- S2/S3: F-/I-prefixed ids redacted; no raw exception text in _req / fault reasons.
Synthetic data only (U0000001, round prices, 0000-padded ids).
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests.fakes import ET
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_entry_fence import _alerts
from tests.test_ibkr_equity import LIVE, _MARKER, _gateway_marker, req, run, stock  # noqa: F401
from tests.test_ibkr_r15_e5d_fixes import _engine, _probe_with_stop

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))


def _state(c):
    rec = wil.read_record(wil.interlock_path(c.orders))[0]
    return None if rec is None else rec


def _stop(ib):
    return next(t for t in ib.trades() if t.order.orderRef == "sa-stop-0001")


def _new_client(ib, c):
    from stock_agent.ibkr.client import IbkrClient
    c2 = IbkrClient(ib=ib, settings=c.settings, order_store=c.orders, fill_journal=c.fills, poll_s=0.01,
                    clock=lambda: ib.now)
    c2.session._mono = c.session._mono
    return c2


# ===================================================================== (1) restart

@pytest.mark.parametrize("loss", ["1100", "none"])
def test_1_a_new_client_after_the_probe_holds_every_write_own_cancels_too(tmp_path, loss):
    """Risk repro: probe + GTC stop, a raw 1100, a NEW IbkrClient on the same files sent a
    cancel of the stop. 'none': no loss at all, a plain restart after the probe holds too."""
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        stop = _stop(ib)
        if loss == "1100":
            ib.errorEvent.emit(-1, 1100, "connectivity lost (synthetic)", None)
            await asyncio.sleep(0)
            assert _state(c)["state"] == wil.HELD and _state(c).get("post_probe") is True
        await c.aclose()
        c2 = _new_client(ib, c)
        await c2.connect()
        seen = _alerts(c2)
        n = (len(ib.placed), len(ib.cancelled))
        try:
            assert "own cancels too" in (c2.post_probe_hold_reason or "")
            with pytest.raises(BrokerError, match="own cancels too"):
                await c2.cancel_order(str(stop.order.permId))
            with pytest.raises(BrokerError):
                await c2.submit_order(req(side="sell", qty=1, type="limit", limit_price=30.0,
                                          position_intent="sell_to_close", client_order_id="sa-exit-0001"))
            ib.status(stop, "Inactive", filled=0)             # U3: the Inactive own stop is not cancelled
            await asyncio.sleep(0)
            try:
                await c2.submit_order(req(side="sell", qty=1, type="limit", limit_price=30.0,
                                          position_intent="sell_to_close", client_order_id="sa-exit-0002"))
            except BrokerError:
                pass
            assert (len(ib.placed), len(ib.cancelled)) == n
            assert _state(c2)["state"] == wil.HELD and _state(c2).get("post_probe") is True
            del seen
        finally:
            await c2.aclose()
    run(go())


class _Kill(BaseException):
    pass


@pytest.mark.parametrize("point", ["before_consume", "after_consume", "after_mark", "after_send"])
def test_1_process_death_at_each_kill_point(tmp_path, monkeypatch, point):
    """On-disk order: consume_probe COMMIT (FULL) -> _probe_socket_check -> _socket_gate ->
    _probe_sent mark -> placeOrder. A death anywhere after the commit holds every write on
    the next start; before it, nothing was consumed and nothing is held."""
    from tests.test_ibkr_entry_fence import _send
    from tests.test_ibkr_probe_send import _armed, _quote

    async def go():
        ib, c = await _armed(tmp_path)
        real_place = ib.placeOrder
        if point == "before_consume":
            monkeypatch.setattr(c.orders, "consume_probe", lambda *a, **k: (_ for _ in ()).throw(_Kill()))
        elif point == "after_consume":
            monkeypatch.setattr(c, "_probe_socket_check", lambda *a, **k: (_ for _ in ()).throw(_Kill()))
        elif point == "after_mark":
            monkeypatch.setattr(ib, "placeOrder", lambda *a, **k: (_ for _ in ()).throw(_Kill()))
        else:
            def place(*a, **k):
                real_place(*a, **k)
                raise _Kill()
            monkeypatch.setattr(ib, "placeOrder", place)
        monkeypatch.setattr(c, "_post_probe_lost", lambda *a, **k: None)   # a dead process writes nothing
        with pytest.raises(_Kill):
            await _send(c, _quote(ib))
        monkeypatch.undo()
        with monkeypatch.context() as m:
            for name in ("cas", "write_state", "provision_held"):
                m.setattr(wil, name, lambda *a, **k: {})
            try:
                await c.aclose()
            except BaseException:  # noqa: BLE001
                pass
        c2 = _new_client(ib, c)
        try:
            await c2.connect()
        except Exception:  # noqa: BLE001
            pass
        n = (len(ib.placed), len(ib.cancelled))
        try:
            if point == "before_consume":
                assert c2.post_probe_hold_reason is None
                assert not c2.orders.fence_state()["probe_used"]
            else:
                assert "own cancels too" in (c2.post_probe_hold_reason or "")
                assert _state(c2)["state"] == wil.HELD
                probe = next((t for t in ib.trades() if (t.order.orderRef or "").startswith("sa-p")), None)
                if probe is not None:
                    with pytest.raises(BrokerError):
                        await c2.cancel_order(str(probe.order.permId))
                with pytest.raises(BrokerError):
                    await c2.submit_order(req(side="sell", qty=1, type="limit", limit_price=30.0,
                                              position_intent="sell_to_close", client_order_id="sa-exit-0003"))
                assert (len(ib.placed), len(ib.cancelled)) == n
        finally:
            await c2.aclose()
    run(go())


def test_1_an_unreadable_fence_holds_all_writes(tmp_path, monkeypatch):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        await c.aclose()
        c2 = _new_client(ib, c)
        monkeypatch.setattr(c2.orders, "fence_state", lambda: (_ for _ in ()).throw(OSError(5, "io")))
        why = c2._durable_post_probe(None)
        assert why and "unreadable" in why and "own cancels too" in why
    run(go())


def test_1_the_post_probe_flag_is_carried_and_never_cleared(tmp_path):
    p = tmp_path / "x.write-interlock"
    rec = wil.write_state(p, wil.HELD, why="w", post_probe=True)
    with pytest.raises(RuntimeError, match="post-probe"):
        wil.cas(p, rec["nonce"], wil.CLEARED, expect=wil.HELD)
    rec2 = wil.cas(p, rec["nonce"], wil.FAULT, expect=wil.HELD, why="f")
    assert rec2.get("post_probe") is True


# ===================================================================== (2) flat proof

async def _stop_filled(tmp_path):
    ib, c = await _probe_with_stop(tmp_path)
    t = _stop(ib)
    ib.fill(t, 1, 27.0, "0000e2").execution.time = ib.now
    await asyncio.sleep(0)
    ib.positions = []
    return ib, c, t


def _pos(qty, con=None, account=LIVE):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_entry_fence import SPYX_CON
    return Position(account, stock("SPYX", con or SPYX_CON), qty, 30.0)


def test_2_control_an_exact_attributed_flat_is_proven(tmp_path):
    async def go():
        ib, c, _t = await _stop_filled(tmp_path)
        try:
            assert await c.verify_probe_flat("SPYX") is None
            assert await c.verify_probe_flat("SPYX", c.orders.probe_record()["ref"]) is None
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("rows", ["nan", "inf", "neg_inf", "plus_minus", "two_zero", "negative", "long",
                                  "other_account"])
def test_2_an_incoherent_or_non_flat_position_read_is_not_flat(tmp_path, rows):
    async def go():
        ib, c, _t = await _stop_filled(tmp_path)
        ib.positions = {"nan": [_pos(math.nan)], "inf": [_pos(math.inf)], "neg_inf": [_pos(-math.inf)],
                        "plus_minus": [_pos(1.0), _pos(-1.0)], "two_zero": [_pos(0.0), _pos(0.0)],
                        "negative": [_pos(-1.0)], "long": [_pos(1.0)],
                        "other_account": [_pos(0.0, account="U0000002")]}[rows]
        try:
            assert await c.verify_probe_flat("SPYX") is not None
        finally:
            await c.aclose()
    run(go())


def test_2_absence_without_a_closing_sell_is_not_flat(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        ib.status(_stop(ib), "Cancelled", filled=0)
        ib.positions = []
        try:
            why = await c.verify_probe_flat("SPYX")
            assert why is not None and "closing SELL" in why
        finally:
            await c.aclose()
    run(go())


def test_2_a_cancelled_0_stop_next_to_its_full_sell_is_a_paged_conflict(tmp_path):
    async def go():
        ib, c, t = await _stop_filled(tmp_path)
        ib.status(t, "Cancelled", filled=0)               # the same stop: Cancelled/0 + a full SELL
        await asyncio.sleep(0)
        seen = _alerts(c)
        try:
            why = await c.verify_probe_flat("SPYX")
            assert why is not None and "conflict" in why
            assert any(x[0] == "critical" and "conflicting SELL" in x[1] for x in seen)
        finally:
            await c.aclose()
    run(go())


def test_2_a_non_terminal_stop_with_its_execution_is_not_flat(tmp_path):
    async def go():
        ib, c, t = await _stop_filled(tmp_path)
        ib.status(t, "Submitted", filled=1)              # the execution, but no terminal status
        await asyncio.sleep(0)
        ib._trades.remove(t)                             # and no longer listed: only the status says
        try:
            why = await c.verify_probe_flat("SPYX")
            assert why is not None and "terminal" in why
        finally:
            await c.aclose()
    run(go())


def test_2_a_stray_order_of_the_symbol_and_the_wrong_probe_are_not_flat(tmp_path):
    async def go():
        ib, c, _t = await _stop_filled(tmp_path)
        try:
            assert await c.verify_probe_flat("SPYX", "sa-probe-999999999999") is not None
            ib.add_foreign(symbol="SPYX", action="SELL", qty=1, order_type="LMT", client_id=3, order_id=2)
            assert await c.verify_probe_flat("SPYX") is not None
        finally:
            await c.aclose()
    run(go())


# ===================================================================== (3)/(4) monitor + engine

def _sched(tmp_path, monkeypatch, eng):
    from tests.test_scheduler_lifecycle import build
    from types import SimpleNamespace
    d = tmp_path / "sched"
    d.mkdir(exist_ok=True)
    sched, _ = build(d, monkeypatch, datetime(2026, 11, 23, 10, 0, tzinfo=ET), engine=eng)
    eng.broker.capabilities = SimpleNamespace(session_recovery=True, name="ibkr")
    sched.broker = eng.broker
    pages = []

    async def alert(severity, title, body, *, key=None):
        pages.append((severity, title, body))
    sched._alert = alert
    return sched, pages


@pytest.mark.parametrize("how", ["timeout", "error", "cancelled"])
def test_3_a_recheck_that_does_not_complete_revokes_the_proof(world, tmp_path, monkeypatch, how):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    sched, pages = _sched(tmp_path, monkeypatch, eng)
    assert eng.unproven_probes() == []

    async def bad(refresh=False):
        if how == "cancelled":
            raise asyncio.CancelledError()
        if how == "error":
            raise RuntimeError("synthetic")
        await asyncio.Event().wait()                    # never answers
    monkeypatch.setattr(eng, "recheck_probe_stops", bad)
    real_timeout = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda s: real_timeout(0.05))
    sched._probe_monitor_generation = eng.broker.connection_generation
    sched._probe_monitor_at = -1e9
    try:
        run(sched._monitor_probe_stops())
    except asyncio.CancelledError:
        assert how == "cancelled"
    assert eng.unproven_probes(), how
    assert calls["freeze"]
    if how != "cancelled":
        assert [p for p in pages if p[0] == "critical" and "re-check failed" in p[1]]


def test_4_the_mark_is_taken_before_the_proof_and_a_mid_proof_event_reruns(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    sched, pages = _sched(tmp_path, monkeypatch, eng)
    mark, runs = {"v": 0}, []
    eng.broker.probe_event_mark = lambda: mark["v"]

    async def recheck(refresh=False):
        runs.append(mark["v"])
        mark["v"] += 1                                  # an order/fill/position event during the proof
    monkeypatch.setattr(eng, "recheck_probe_stops", recheck)
    run(sched._monitor_probe_stops())
    run(sched._monitor_probe_stops())                   # the mark moved during the first: re-run
    assert runs == [0, 1]


def test_4_a_generation_change_during_the_proof_discards_it(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    sched, pages = _sched(tmp_path, monkeypatch, eng)

    async def recheck(refresh=False):
        eng.broker.connection_generation += 1
    monkeypatch.setattr(eng, "recheck_probe_stops", recheck)
    run(sched._monitor_probe_stops())
    assert eng.unproven_probes() and [p for p in pages if p[0] == "critical"]


def test_4_the_engine_never_stores_a_proof_whose_epoch_moved(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    real = eng.broker.verify_probe_stop

    async def verify(symbol, stop_price=None):
        why = await real(symbol, stop_price)
        eng.broker.connection_generation += 1           # the connection changed during the read
        return why
    eng.broker.verify_probe_stop = verify
    ref = eng.filled_probes()[0].client_order_id
    assert run(eng._verify_probe_stop("SPYX", ref)) is False
    assert eng.unproven_probes()


def test_4_a_stop_proof_older_than_60s_is_no_proof(world, tmp_path, monkeypatch):
    from stock_agent import execution as ex
    eng, calls = _engine(world, tmp_path, monkeypatch)
    assert eng.unproven_probes() == []
    t0 = ex._time.monotonic()
    monkeypatch.setattr(ex._time, "monotonic", lambda: t0 + 61)
    assert eng.unproven_probes()
    monkeypatch.setattr(ex._time, "monotonic", lambda: t0 + 59)
    assert eng.unproven_probes() == []


# ===================================================================== security

def test_s1_a_second_handshake_in_one_pending_admission_sends_nothing_and_holds(tmp_path):
    from types import SimpleNamespace

    from stock_agent.ibkr.client import IbkrClient
    sent = []
    conn = SimpleNamespace(sendMsg=lambda m: sent.append(m))
    ib = SimpleNamespace(client=SimpleNamespace(conn=conn))
    c = IbkrClient.__new__(IbkrClient)
    held = []
    c._boundary_blocked, c._admission_handshakes, c._proof_rec = False, 0, None
    c._bootstrap_pending = {"nonce": "0000", "state": wil.CLEARED}
    c._at_evidence_boundary = lambda: setattr(c, "_proof_rec", {"nonce": "0001", "state": wil.CLEARED})
    c._hold_after_dispatch = lambda why: (held.append(why), setattr(c, "_bootstrap_pending", None))
    c.session = SimpleNamespace(_safe_disconnect=lambda: held.append("drop"))
    assert c._hook_evidence_boundary(ib)
    conn.sendMsg(b"API\0v100..176")                      # attempt 2: TCP up, handshake out
    conn.sendMsg(b"\0\0\0\x0271")                          # its startApi
    assert len(sent) == 2
    c._bootstrap_pending = {"nonce": "0001", "state": wil.CLEARED}   # still pending (stalled, dropped)
    conn.sendMsg(b"API\0v100..176")                      # attempt 3: a new socket's handshake
    conn.sendMsg(b"\0\0\0\x0271")
    assert len(sent) == 2 and held and "reconnect during the start proof" in held[0]


@pytest.mark.parametrize("ident", ["F0000001", "I0000001", "U0000001", "DU000001"])
def test_s2_every_account_prefix_is_redacted(ident):
    from stock_agent.logging_setup import redact_text
    assert ident not in redact_text(f"API connection failed: account {ident} rejected")


@pytest.mark.parametrize("keep", ["fa0123456789", "f0000001ab", "F261218C00025000", "I261218P00025000",
                                  "SPYX   261218C00025000", "sha256 e3b0c44298fc1c149afbf4c8996fb924"])
def test_s2_hex_digests_and_occ_symbols_are_kept(keep):
    from stock_agent.logging_setup import redact_text
    assert keep in redact_text(f"x {keep} y")


def test_s3_raw_exception_text_never_reaches_req_errors_or_fault_reasons(tmp_path):
    from stock_agent.ibkr.client import _safe_reason

    leak = "acct U0000001 advisor F0000001 balance 250000.00 order 900000"
    out = _safe_reason(f"sell evidence write failed ({leak})")
    assert all(x not in out for x in ("U0000001", "F0000001", "250000.00", "900000")), out

    async def go():
        ib, c = await _probe_with_stop(tmp_path)

        async def boom(*a, **k):
            raise RuntimeError(leak)
        try:
            with pytest.raises(BrokerError) as ei:
                await c._req(boom, "reqPositions")
            assert all(x not in str(ei.value) for x in ("U0000001", "F0000001", "250000.00", "900000"))
        finally:
            await c.aclose()
    run(go())
