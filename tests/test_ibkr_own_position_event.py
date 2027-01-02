"""LR7 v2 (2 Jan 2027, real-host dry run): ib_async 2.1.0 wrapper.position emits positionEvent for
a reqPositions request's OWN rows, and connectAsync always runs reqPositionsAsync. The position
signal is change-keyed: an in-flight row equal to the known position (the last sound,
same-generation positions request's snapshot), the first of its key in that flight, is not
counted; anything else is, at once; the settle counts any difference from the known positions;
and no coherence-gated commit passes while a positions request is in flight. Synthetic only."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
import math
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from tests import ibkr_exec_wire
from tests.test_ibkr_detached_stop_lr import D_ITEM, _rehearse_ev
from tests.test_ibkr_detached_stop_store import _evidence, _ready, _roll
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_first_fill_readback import _clear, _frozen
from tests.test_ibkr_rearm import _held, _rearm, _restart
from tests.test_ibkr_rearm_release import _request, _running, _s2mod  # at import: its real stage2_risk
from tests.test_ibkr_real_store_writes import _cbf, _no_sends, _readback, changed, snapshot
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401


@pytest.fixture(autouse=True)
def _exec_wire(monkeypatch):
    ibkr_exec_wire.install(monkeypatch)           # the raw executions wire, as the rehearsal tests use


def _with(p, **kw):
    return p._replace(**kw) if hasattr(p, "_replace") else replace(p, **kw)    # ib_async namedtuple / fake


def _count_position_events(ib):
    seen = []
    ib.positionEvent += lambda *a: seen.append(a[0] if a else None)
    return seen


def _count_connects(ib):
    real, seen = ib.connectAsync, []

    async def connect(*a, **kw):
        n = len(_events)
        out = await real(*a, **kw)
        seen.append(len(_events) - n)              # position events delivered inside connectAsync
        return out
    _events = _count_position_events(ib)
    ib.connectAsync = connect
    return seen, _events


def _wrap_positions(ib, during=None, after=None):
    """Run ``during(rows)`` inside the positions request (after the fake's own row events,
    before it returns) and let ``after(rows)`` replace the answer."""
    real = ib.reqPositionsAsync

    async def req():
        rows = await real()
        if during is not None:
            during(rows)
        return after(rows) if after is not None else rows
    ib.reqPositionsAsync = req


# ------------------------------------------------------------------ D and the operator, end to end


def test_the_reviewed_clear_passes_with_a_held_position_under_faithful_events(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        seen = _count_position_events(ib)
        sig0 = c._sig
        got = await _clear(c, sha)
        assert seen and all(p.position == 1 for p in seen)        # the fake emitted the own row
        assert got["cleared"] == ["bracket_unprotected"]
        assert c._sig == sig0 and c._pos_flight is None
        await c.aclose()
    run(go())


def test_the_operator_d_verb_passes_end_to_end_from_a_fresh_connect(tmp_path, monkeypatch, s2):
    """The real clear-bracket-freeze verb (ibkr_operator, a new client that connects): the
    connect-time events are counted before any mark, the reconcile read seeds the known
    positions on the new generation, and D's own read of the held share is not counted."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    assert [float(p.position) for p in w.ib.positions] == [1.0]
    connects, events = _count_connects(w.ib)
    code, body = _cbf(w, pin=True)
    assert code == 0 and body["result"]["cleared"] == ["bracket_unprotected"], body
    assert connects == [1] and len(events) >= 3                     # connect, reconcile read, D's read
    _no_sends(w, s2)


def test_the_operator_rehearsal_row_passes_end_to_end_and_writes_nothing(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    rb, _inv = _readback(w, tmp_path)
    path = _evidence(w)
    connects, events = _count_connects(w.ib)
    before, clients = snapshot(w), []
    code, text, body = _rehearse_ev(w, rb, path, clients)
    assert connects and connects[0] == 1 and events                 # a fresh connect with the held row
    assert changed(before, snapshot(w)) == []
    items = {r["item"]: r for r in body["items"]}
    assert items[D_ITEM]["result"] == "PASS", body
    assert code == 0 and body["ok"] is True, text
    _no_sends(w, s2)


def _around_protection(c, fn):
    """Run ``fn`` after D's reads (its positions snapshot held), before its protection check."""
    real = c._group_protection

    async def wrapped(*a, **kw):
        await fn()
        return await real(*a, **kw)
    c._group_protection = wrapped


def test_a_suspended_d_refuses_when_another_read_sees_a_changed_row(tmp_path, monkeypatch, s2):
    """Risk R1: D holds its positions snapshot; another positions read returns a CHANGED row
    whose own event matches that read's snapshot -> the change counts, D refuses."""
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)

        async def other_read():
            ib.positions[:] = [_with(p, position=2.0) for p in ib.positions]
            await c._positions()
        _around_protection(c, other_read)
        with pytest.raises(BrokerError):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


def test_no_commit_while_another_positions_request_is_in_flight(tmp_path, monkeypatch, s2):
    """V2-A: a proof holds its mark; another task's positions request is in flight at the
    commit check -> refused, nothing written; after it settles unchanged a new attempt passes."""
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        real, gate, task = ib.reqPositionsAsync, asyncio.Event(), []

        async def gated():
            await gate.wait()
            return await real()

        async def start_other():
            ib.reqPositionsAsync = gated
            task.append(asyncio.ensure_future(c._positions()))
            for _ in range(5):
                await asyncio.sleep(0)
            assert c._pos_flight is not None
        _around_protection(c, start_other)
        audit0 = wil.read_freeze_audit(wil.freeze_path(c.orders))
        with pytest.raises(BrokerError):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        assert wil.read_freeze_audit(wil.freeze_path(c.orders)) == audit0
        sig0 = c._sig
        gate.set()
        await task[0]
        assert c._sig == sig0 and c._pos_flight is None            # settled unchanged
        del c._group_protection
        ib.reqPositionsAsync = real
        assert (await _clear(c, sha))["cleared"] == ["bracket_unprotected"]
        await c.aclose()
    run(go())


def test_a_position_change_after_the_last_helper_read_refuses_d_once_then_a_retry_passes(tmp_path, monkeypatch, s2):
    """LR7 v2 / V2-B (accepted, fail closed): the change event counts when it arrives and D's
    own read still differs from the known positions, so D refuses once with nothing written;
    that read's settle makes the snapshot known, so the retry passes."""
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        ib.positions[:] = [_with(p, avgCost=41.0) for p in ib.positions]     # same share, new cost
        sig0 = c._sig
        ib.positionEvent.emit(ib.positions[0])                               # unsolicited, no request
        assert c._sig == sig0 + 1
        audit0 = wil.read_freeze_audit(wil.freeze_path(c.orders))
        with pytest.raises(BrokerError):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        assert wil.read_freeze_audit(wil.freeze_path(c.orders)) == audit0
        assert (await _clear(c, sha))["cleared"] == ["bracket_unprotected"]
        await c.aclose()
    run(go())


def test_bootstrap_coherent_refuses_while_a_positions_request_is_in_flight(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        import time
        inv = {"coherence": list(c.coherence()), "t0_mono": time.monotonic()}
        assert c.bootstrap_coherent(inv) is None
        c._pos_flight = set()
        assert c.bootstrap_coherent(inv) is not None
        c._pos_flight = None
        assert c.bootstrap_coherent(inv) is None
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ what counts, both entry points


async def _seeded(tmp_path, monkeypatch):
    """A connected client whose last sound positions request saw one held row."""
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import stock
    from tests.test_ibkr_stage2_bracket import _s2_client
    ib, c = await _s2_client(tmp_path, monkeypatch)
    ib.positions[:] = [Position("U0000001", stock("SPYX", 1000001), 1.0, 40.0)]
    await c._positions()
    assert c._pos_known[0] == c.session.connection_generation and len(c._pos_known[1]) == 1
    return ib, c


async def _read(c, entry):
    try:
        if entry == "positions":
            await c._positions()
        else:
            await c._keyed_positions()        # bootstrap_inventory's positions read
    except (BrokerError, ConnectionError, TypeError):
        pass


ENTRIES = ["positions", "bootstrap"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_an_unchanged_read_is_not_counted_and_two_are_not_either(tmp_path, monkeypatch, s2, entry):
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        seen = _count_position_events(ib)
        sig0 = c._sig
        await _read(c, entry)
        await _read(c, entry)
        assert len(seen) == 2 and c._sig == sig0
        await c.aclose()
    run(go())


def _inject(ib, c, kind):
    held = ib.positions[0]
    if kind == "outside":
        ib.positionEvent.emit(held)
    elif kind == "changed_qty":
        ib.positions[:] = [_with(held, position=2.0)]
    elif kind == "changed_avg":
        ib.positions[:] = [_with(held, avgCost=41.0)]
    elif kind == "vanished":
        ib.positions[:] = []
    elif kind == "unsound":
        ib.positions.append(held)                                    # one (account, conId) twice
    elif kind == "failed":
        def boom(rows):
            raise ConnectionError("positions request failed (test)")
        _wrap_positions(ib, after=boom)
    elif kind == "none":
        _wrap_positions(ib, after=lambda rows: None)
    elif kind == "generation":
        _wrap_positions(ib, during=lambda rows: setattr(c.session, "connection_generation",
                                                         c.session.connection_generation + 1))
    elif kind == "no_event":
        async def silent():
            return list(ib.positions)                                # the row, with no event
        ib.reqPositionsAsync = silent
    else:
        ev = {"duplicate": held, "unknown_contract": _with(held, contract=SimpleNamespace(conId=0, symbol="SPYX")),
              "unreadable_qty": _with(held, position=math.nan)}[kind]
        _wrap_positions(ib, during=lambda rows: ib.positionEvent.emit(ev))


KINDS = ["outside", "changed_qty", "changed_avg", "unknown_contract", "unreadable_qty", "duplicate", "unsound",
         "generation", "failed", "none", "vanished", "no_event"]


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", KINDS)
def test_everything_else_still_counts(tmp_path, monkeypatch, s2, kind, entry):
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        sig0, mark = c._sig, c.coherence()
        _inject(ib, c, kind)
        await _read(c, entry)
        assert c._sig > sig0 and c._coh_moved(mark)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_snapshot_with_an_unreadable_average_cost_counts_and_clears_the_known_positions(tmp_path, monkeypatch, s2,
                                                                                      entry):
    """Risk Q3 on 95dcd74: a returned row with an unreadable avgCost (its quantity is sound) is never
    kept as known, not even beside a readable row; the next unchanged read counts again."""
    async def go():
        from tests.test_ibkr_equity import stock
        ib, c = await _seeded(tmp_path, monkeypatch)
        held = ib.positions[0]
        ib.positions[:] = [held, _with(held, contract=stock("QQQX", 1000002), avgCost=math.nan)]
        sig0 = c._sig
        await _read(c, entry)
        assert c._sig > sig0 and c._pos_known == (-1, {})
        ib.positions[:] = [held]
        sig1 = c._sig
        await _read(c, entry)                      # nothing known: the held row counts once more
        assert c._sig > sig1 and c._pos_known[0] == c.session.connection_generation
        await c.aclose()
    run(go())


@pytest.mark.parametrize("kind", ["changed_qty", "vanished", "outside", "unsound", "failed"])
def test_everything_else_still_refuses_the_clear(tmp_path, monkeypatch, s2, kind):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        real = ib.reqAllOpenOrdersAsync

        async def open_orders():                   # D reads open orders first, then positions
            out = await real()
            _inject(ib, c, kind)
            return out
        ib.reqAllOpenOrdersAsync = open_orders
        with pytest.raises(BrokerError):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


@pytest.mark.parametrize("kind", ["openOrder", "orderStatus", "execDetails", "commissionReport", "updatePortfolio"])
def test_every_other_inventory_event_still_refuses_the_clear(tmp_path, monkeypatch, s2, kind):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)

        def emit(rows):
            held = rows[0]
            if kind == "openOrder":
                ib.openOrderEvent.emit(SimpleNamespace())
            elif kind == "updatePortfolio":
                ib.updatePortfolioEvent.emit(SimpleNamespace(account=held.account, contract=held.contract,
                                                             position=1.0))
            else:                                  # their coherence handler, with the SDK's arity
                c._on_signal(*[SimpleNamespace()] * {"orderStatus": 1, "execDetails": 2, "commissionReport": 3}[kind])
        _wrap_positions(ib, during=emit)
        with pytest.raises(BrokerError):
            await _clear(c, sha)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("entry", ENTRIES)
def test_an_in_flight_event_for_a_row_the_snapshot_lacks_counts(tmp_path, monkeypatch, s2, entry):
    """Lead mutation M4 on 95dcd74: a readable first event for a contract that is neither known nor
    in the returned snapshot is a real change; only equality with the known position exempts a row."""
    async def go():
        from tests.test_ibkr_equity import stock
        ib, c = await _seeded(tmp_path, monkeypatch)
        other = _with(ib.positions[0], contract=stock("QQQX", 1000002))
        sig0, mark = c._sig, c.coherence()
        _wrap_positions(ib, during=lambda rows: ib.positionEvent.emit(other))
        await _read(c, entry)
        assert c._sig == sig0 + 1 and c._coh_moved(mark)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", ["unsound", "failed", "none", "generation"])
def test_a_request_that_is_not_a_sound_snapshot_clears_the_known_positions(tmp_path, monkeypatch, s2, kind, entry):
    """Lead mutations M9 / M16 on 95dcd74: nothing stays known after such a request (V2-B)."""
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        _inject(ib, c, kind)
        await _read(c, entry)
        assert c._pos_known == (-1, {})
        await c.aclose()
    run(go())


@pytest.mark.parametrize("entry", ENTRIES)
def test_the_known_positions_of_an_earlier_generation_exempt_nothing(tmp_path, monkeypatch, s2, entry):
    """Lead mutations M5 / M14 on 95dcd74: on a new generation the unchanged row's event counts AND
    the settle counts (two independent checks), and only then is the snapshot known again."""
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        c.session.connection_generation += 1
        sig0 = c._sig
        await _read(c, entry)
        assert c._sig == sig0 + 2 and c._pos_known[0] == c.session.connection_generation
        await c.aclose()
    run(go())


def test_the_skip_is_for_the_exact_emitted_row_only(tmp_path, monkeypatch, s2):
    """Lead mutation M1 on 95dcd74: if the generic handler does not run for the row's own emission,
    the marker must not swallow the next, different event."""
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        ib.positionEvent -= c._on_signal                 # the row's own emission never reaches it
        sig0 = c._sig
        _wrap_positions(ib, during=lambda rows: c._on_signal(SimpleNamespace()))   # a real orderStatus
        await c._positions()
        assert c._sig == sig0 + 1
        await c.aclose()
    run(go())


def test_a_mark_taken_mid_flight_never_matches_after_a_real_event(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _seeded(tmp_path, monkeypatch)
        marks = []

        def during(rows):
            marks.append(c.coherence())
            assert c._coh_moved(marks[0])                           # V2-A: in flight = moved
            c._on_signal(SimpleNamespace())                          # a real orderStatus event
        _wrap_positions(ib, during=during)
        await c._positions()
        assert c.coherence() != marks[0] and c._coh_moved(marks[0])
        await c.aclose()
    run(go())


def test_flat_cuts_then_a_newer_non_flat_bootstrap_read_is_exposure_or_unknown(tmp_path, monkeypatch, s2):
    """Risk R4: bootstrap's positions read clears the last snapshot and the positions cut
    before its request, and its non-flat row differs from the known (flat) positions."""
    from stock_agent.ibkr.ib_types import Position
    from tests.test_ibkr_equity import LIVE, stock
    from tests.test_ibkr_mode_pin import _lapse_client

    async def go():
        ib, c, _pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        c.offset = 180.0
        await c._refresh_open()
        await c._positions()
        assert not c._regime_lapse_exposure_or_unknown()
        ib.positions = [Position(LIVE, stock("SPYX", 1340), 10.0, 52.34)]
        sig0 = c._sig
        assert len(await c._keyed_positions()) == 1
        assert c._sig > sig0 and c._last_positions is None and c._positions_cut is None
        assert c._regime_lapse_exposure_or_unknown() is True
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ the real SDK


def test_the_real_sdk_wrapper_emits_position_event_for_a_requests_own_rows():
    """ib_async 2.1.0 wrapper.position: the request row and the emitted event are one object;
    the client's two handlers on that real IB do not count it when it equals the known
    position and it is the first of its key in the flight, and count a second one."""
    ib_async = pytest.importorskip("ib_async")
    from stock_agent.ibkr.client import IbkrClient

    ib = ib_async.IB()
    me = SimpleNamespace(_pos_captures=[], _pos_epoch={}, _pos_unknown=0, _sig=0, _pos_skip=None,
                         _pos_flight=set(), session=SimpleNamespace(connection_generation=1),
                         _pos_known=(1, {("U0000001", 1000001): (Decimal(1), Decimal(40))}))
    me._pos_row, me._pos_con = IbkrClient._pos_row, IbkrClient._pos_con
    me._pos_bump = lambda item: IbkrClient._pos_bump(me, item)
    seen = []
    ib.positionEvent += lambda item: seen.append(item)
    ib.positionEvent += lambda item: IbkrClient._on_position(me, item)
    ib.positionEvent += lambda *a: IbkrClient._on_signal(me, *a)
    ib.wrapper._results["positions"] = []
    con = ib_async.Contract(conId=1000001, symbol="SPYX", secType="STK")
    ib.wrapper.position("U0000001", con, 1.0, 40.0)
    rows = ib.wrapper._results["positions"]
    assert len(seen) == 1 and seen[0] is rows[0]                     # the SDK emits the request's row
    assert me._sig == 0 and me._pos_flight == {("U0000001", 1000001)}
    ib.wrapper.position("U0000001", con, 1.0, 40.0)                  # a second event for that key
    assert me._sig == 1


# ------------------------------------------------------------------ V2-A at the three re-arm commit points


def _flight_after(monkeypatch, c, ib, holder, name):
    """After ``holder.name`` (the verb's last await before its commit check) returns, another
    task's positions request is left in flight (gated) through the check. Returns settle()."""
    real_fn, real_req, gate, tasks = getattr(holder, name), ib.reqPositionsAsync, asyncio.Event(), []

    async def gated():
        await gate.wait()
        return await real_req()

    async def wrapped(*a, **kw):
        out = await real_fn(*a, **kw)
        if not tasks:
            ib.reqPositionsAsync = gated
            tasks.append(asyncio.ensure_future(c._positions()))
            for _ in range(5):
                await asyncio.sleep(0)
            assert c._pos_flight is not None
        return out
    monkeypatch.setattr(holder, name, wrapped)

    async def settle():
        assert tasks, "the verb did not reach its last read"
        sig0 = c._sig
        gate.set()
        await tasks[0]
        assert c._sig == sig0 and c._pos_flight is None                # it settled unchanged
        ib.reqPositionsAsync = real_req
        monkeypatch.setattr(holder, name, real_fn)
    return settle


def _durable(path):
    fp = path.with_name(path.name[: -len(".write-interlock")] + ".entry-freeze")
    files = [path, wil.rearm_audit_path(path), fp, fp.with_name(fp.name + "-audit")]
    return {str(f): (f.read_bytes() if f.exists() else None) for f in files}


def test_clear_all_writes_hold_refuses_while_a_positions_request_is_in_flight(tmp_path, monkeypatch, s2):
    """M20: the re-arm verb; a positions request in flight at its commit check -> refused
    with its 'changed during the re-arm' reason, nothing durable, nothing sent; after it
    settles unchanged the same verb passes (the control)."""

    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        sent, before = (len(ib.placed), len(ib.cancelled)), _durable(path)
        settle = _flight_after(monkeypatch, c, ib, c, "_rearm_gaps")
        with pytest.raises(BrokerError, match="changed during the re-arm"):
            await _rearm(c, path)
        assert _durable(path) == before and wil.read_record(path)[0]["state"] == wil.HELD
        await settle()
        assert (await _rearm(c, path))["state"] == wil.REARMED                # control: it passes
        assert (len(ib.placed), len(ib.cancelled)) == sent
        await c.aclose()
    run(go())


@pytest.mark.parametrize("flight", [False, True])
def test_the_rearm_start_reproof_holds_and_pages_while_a_positions_request_is_in_flight(
        tmp_path, monkeypatch, s2, flight):
    """M21: _rearm_admit (the next start's re-proof of a REARMED record). Control: RUNNING.
    In flight at its commit check: its existing sticky outcome, all writes HELD and a page."""

    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        _restart(c)
        pages = []
        real_page = c._page_interlock
        monkeypatch.setattr(c, "_page_interlock", lambda why: (pages.append(why), real_page(why))[1])
        sent = (len(ib.placed), len(ib.cancelled))
        if flight:
            settle = _flight_after(monkeypatch, c, ib, c, "_rearm_gaps")
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        if flight:
            await settle()
            assert rec["state"] == wil.HELD and wil.all_writes_held(rec) and not c._interlock_armed
            assert pages and "changed during the re-proof" in pages[-1]
        else:
            assert rec["state"] == wil.RUNNING and not pages
        assert (len(ib.placed), len(ib.cancelled)) == sent
        await c.aclose()
    run(go())


def test_the_rearm_release_refuses_while_a_positions_request_is_in_flight(tmp_path, monkeypatch, s2):
    """M22: release_rearm_admission; in flight at its commit check -> refused with its
    'changed during the reads' reason, the block stays, nothing durable, nothing sent; a new
    request after the settle is released (the control)."""
    from stock_agent.ibkr import rearm_release as rr

    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        sent, rec0 = (len(ib.placed), len(ib.cancelled)), path.read_bytes()
        settle = _flight_after(monkeypatch, c, ib, _s2mod(), "snapshot")
        _request(path)
        res = await rr.process(c)
        assert res["outcome"] == "refused" and "changed during the reads" in res["reason"], res
        assert "rearm_admission" in c.session.entry_blocks and path.read_bytes() == rec0
        await settle()
        _request(path)
        assert (await rr.process(c))["outcome"] == "released"                  # control: it passes
        assert (len(ib.placed), len(ib.cancelled)) == sent
        await c.aclose()
    run(go())
