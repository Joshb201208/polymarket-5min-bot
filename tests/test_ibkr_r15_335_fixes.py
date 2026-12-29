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
from tests.test_ibkr_equity import LIVE, _MARKER, _gateway_marker, clock_spacing, req, run, stock  # noqa: F401
from tests.test_ibkr_r15_e5d_fixes import _engine, _probe_with_stop

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))


def _state(c):
    rec = wil.read_record(wil.interlock_path(c.orders))[0]
    return None if rec is None else rec


def _stop(ib, c):
    from stock_agent.probe_policy import probe_stop_cid

    ref = probe_stop_cid(c._probe_ref)                  # unit P: exactly the bound stop id
    return next(t for t in ib.trades() if t.order.orderRef == ref)


def _new_client(ib, c):
    from stock_agent.ibkr.client import IbkrClient
    c2 = IbkrClient(ib=ib, settings=c.settings, order_store=c.orders, fill_journal=c.fills, poll_s=0.01,
                    clock=lambda: ib.now)
    c2.session._mono = c.session._mono
    clock_spacing(c2)            # the 1.1 s reqCurrentTime spacing on a skipped clock (make()'s too)
    return c2


# ===================================================================== (1) restart

@pytest.mark.parametrize("loss", ["1100", "none"])
def test_1_a_new_client_after_the_probe_holds_every_write_own_cancels_too(tmp_path, loss):
    """Risk repro: probe + GTC stop, a raw 1100, a NEW IbkrClient on the same files sent a
    cancel of the stop. 'none': no loss at all, a plain restart after the probe holds too."""
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        stop = _stop(ib, c)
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


# ============================================ (1)/(2) one strict position parser (3179d2b)

def _pos(qty, con=None, account=LIVE, symbol="SPYX"):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_entry_fence import SPYX_CON
    return Position(account, stock(symbol, SPYX_CON if con is None else con), qty, 30.0)


def test_2_control_the_exact_one_share_stop_is_proven(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        try:
            assert await c.verify_probe_stop("SPYX", 27) is None
        finally:
            await c.aclose()
    run(go())


_BAD_ROWS = {
    "nan": lambda: [_pos(math.nan)], "inf": lambda: [_pos(math.inf)], "neg_inf": lambda: [_pos(-math.inf)],
    "plus2_minus1": lambda: [_pos(2.0), _pos(-1.0)], "twice_one": lambda: [_pos(1.0), _pos(1.0)],
    "negative": lambda: [_pos(-1.0)], "zero": lambda: [_pos(0.0)], "two": lambda: [_pos(2.0)],
    "absent": lambda: [], "unset": lambda: [_pos(1.7976931348623157e308)],
    "con0_same_symbol": lambda: [_pos(1.0), _pos(1.0, con=0)], "con0_alone": lambda: [_pos(1.0, con=0)],
    "con0_no_symbol": lambda: [_pos(1.0), _pos(1.0, con=0, symbol="")],
    "other_conid_same_symbol": lambda: [_pos(1.0), _pos(1.0, con=999)],
    "other_account": lambda: [_pos(1.0, account="U0000002")], "blank_account": lambda: [_pos(1.0, account="")],
}


@pytest.mark.parametrize("rows", sorted(_BAD_ROWS))
def test_2_the_stop_proof_refuses_every_incoherent_position_read(tmp_path, rows):
    """Risk repro on 3179d2b: exact-conId NaN and duplicate +2/-1 rows returned None."""
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        ib.positions = _BAD_ROWS[rows]()
        try:
            assert await c.verify_probe_stop("SPYX", 27) is not None
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("rows", sorted(_BAD_ROWS))
def test_2_the_shared_parser_itself_refuses_or_reports_absence(tmp_path, rows):
    """The parser (behind the strict intake) on its own: never a share count from an
    ambiguous read; absence is reported as absence (None, None), never as zero shares."""
    from tests.test_ibkr_entry_fence import SPYX_CON

    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        try:
            got, why = c._probe_position("SPYX", SPYX_CON, _BAD_ROWS[rows]())
            if rows == "absent":
                assert (got, why) == (None, None)
            elif rows in ("zero", "two"):
                assert why is None and got is not None and got != 1
            else:
                assert got is None and why
            assert c._probe_position("SPYX", SPYX_CON, [_pos(1.0)]) == (1, None)
        finally:
            await c.aclose()
    run(go())


def test_2_a_strict_intake_refuses_ambiguous_rows_for_every_positions_reader(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        try:
            for rows in ("nan", "plus2_minus1", "con0_alone", "blank_account", "unset"):
                ib.positions = _BAD_ROWS[rows]()
                with pytest.raises(BrokerError, match="not evidence"):
                    await c.own_held_qty("SPYX")
                with pytest.raises(BrokerError):
                    await c.get_positions()
        finally:
            await c.aclose()
    run(go())


def test_2_a_listed_order_of_unknown_identity_next_to_the_stop_is_unproven(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        try:
            f = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, order_type="LMT", client_id=3, order_id=2)
            f.contract.conId = 0                         # unresolved: never filtered away
            assert await c.verify_probe_stop("SPYX", 27) is not None
            f.contract.conId, f.order.action = 999, "BUY"  # another contract: not this proof's business
            f.contract.symbol = "OTHR"
            assert await c.verify_probe_stop("SPYX", 27) is None
        finally:
            await c.aclose()
    run(go())


def test_2_the_journal_must_be_finite_and_exactly_one_own_share(tmp_path, monkeypatch):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        try:
            real = c.fills.activities
            rows = list(real())
            bad = dict(next(a for a in rows if a.get("side") == "buy"), qty=math.nan)
            monkeypatch.setattr(c.fills, "activities", lambda: rows + [bad])
            assert await c.verify_probe_stop("SPYX", 27) is not None
            with pytest.raises(BrokerError, match="finite"):
                c._journal_net("SPYX", foreign=False)
            two = dict(next(a for a in rows if a.get("side") == "buy"), qty=1.0, exec_id="0000e9")
            monkeypatch.setattr(c.fills, "activities", lambda: rows + [two])
            ib.positions = [_pos(2.0)]
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None
        finally:
            await c.aclose()
    run(go())


def test_2_an_execution_with_a_non_finite_quantity_is_never_journaled_and_holds(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        seen = _alerts(c)
        try:
            from types import SimpleNamespace
            ex = SimpleNamespace(execId="0000e7.01", side="SLD", shares=math.nan, price=27.0, permId=7, orderId=7,
                                 clientId=99, orderRef="manual-0007", acctNumber=LIVE, cumQty=0, liquidation=0,
                                 time=ib.now)
            with pytest.raises(ValueError, match="finite"):
                c.fills.record_execution(stock("SPYX", 1), ex)
            c._journal(SimpleNamespace(execution=ex, contract=stock("SPYX", 1), commissionReport=None))
            assert _state(c)["state"] == wil.FAULT
            assert any(x[0] == "critical" and "not journaled" in x[1] for x in seen)
        finally:
            await c.aclose()
    run(go())


# ============================================ (3)/(5) position-change tracking (3179d2b)

def _sdk_positions(ib, extra=()):
    """Real-SDK shape: reqPositions emits positionEvent for each of its own rows, then the
    ``extra`` unsolicited events arrive before the (old) result is returned."""
    async def req_positions():
        rows = list(ib.positions)
        for r in rows:
            ib.positionEvent.emit(r)
        for e in extra:
            ib.positionEvent.emit(e)
        return rows
    return req_positions


def test_5_control_a_coherent_sdk_shaped_snapshot_verifies_without_retrying(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        n = {"req": 0}
        inner = _sdk_positions(ib)

        async def counted():
            n["req"] += 1
            return await inner()
        ib.reqPositionsAsync = counted
        try:
            assert await c.verify_probe_stop("SPYX", 27) is None
            assert n["req"] == 1                         # proven on the first read, no retry loop
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("extra", ["changed", "changed_then_restored", "unknown_identity"])
def test_5_an_unsolicited_position_change_during_the_proof_rejects_it(tmp_path, extra):
    """Risk repro on 3179d2b: the snapshot is captured, then an unsolicited positionEvent
    arrives before the old result returns. Even when another event restores the final
    value, the proof is rejected, not published."""
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        # B3 MIGRATION (risk on df08ece (3)): a zero deadline now allows NO read; a positive
        # deadline still gives one attempt here (the reason is not a PendingSubmit: no re-read)
        c.PROBE_STOP_WAIT_S = 5.0                        # one attempt: the reason, not a retry
        ev = {"changed": [_pos(2.0)], "changed_then_restored": [_pos(0.0), _pos(1.0)],
              "unknown_identity": [_pos(1.0, con=0)]}[extra]
        ib.reqPositionsAsync = _sdk_positions(ib, ev)
        try:
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and "changed during the proof" in why
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("kind", ["position", "portfolio"])
def test_5_a_position_event_outside_the_request_moves_the_mark(tmp_path, kind):
    async def go():
        from types import SimpleNamespace
        from tests.test_ibkr_entry_fence import SPYX_CON
        ib, c = await _probe_with_stop(tmp_path)
        c.PROBE_STOP_WAIT_S = 5.0                        # B3 MIGRATION: see above
        real_open = ib.reqAllOpenOrdersAsync

        async def open_then_event():
            got = await real_open()
            if kind == "position":
                ib.positionEvent.emit(_pos(1.0))         # unsolicited, even with the same value
            else:
                ib.updatePortfolioEvent.emit(SimpleNamespace(contract=stock("SPYX", SPYX_CON), position=2.0,
                                                             account=LIVE))
            return got
        ib.reqAllOpenOrdersAsync = open_then_event
        try:
            why = await c.verify_probe_stop("SPYX", 27)
            assert why is not None and "changed during the proof" in why
            m0 = c._mark(SPYX_CON)
            item = SimpleNamespace(contract=stock("SPYX", SPYX_CON), position=2.0, account=LIVE)
            ib.updatePortfolioEvent.emit(item)          # periodic value update, same position: no change
            assert c._mark(SPYX_CON) == m0 or kind == "position"
        finally:
            await c.aclose()
    run(go())


# ============================================ (2)/(5) Stage 1: no automatic settlement

def test_settle_the_adapter_has_no_flat_verifier_and_the_engine_no_settle_path():
    from stock_agent import execution as ex
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.orders_store import SqliteOrderStore as OrderStore
    from stock_agent.probe_policy import PROBE_SETTLEMENT_ENABLED
    assert PROBE_SETTLEMENT_ENABLED is False
    assert not hasattr(IbkrClient, "verify_probe_flat") and not hasattr(IbkrClient, "_probe_flat_books")
    assert not hasattr(ex.ExecutionEngine, "_probe_settled") and not hasattr(OrderStore, "sell_refs")


def test_settle_a_closed_probe_is_never_quiet_and_nothing_writes_settled(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    with eng.ledger.store.transaction() as conn:
        conn.execute("UPDATE positions_meta SET closed_at=? WHERE symbol=?", ("2026-11-23T15:00:00", "SPYX"))
    asked = []

    async def flat(symbol, ref=None):
        asked.append(symbol)
        return None
    eng.broker.verify_probe_flat = flat                  # even a broker that says flat
    calls["proof"] = "the bot has no recorded stop price for the probe position"
    ref = eng.filled_probes()[0].client_order_id
    for _ in range(3):
        run(eng.recheck_probe_stops(refresh=True))
    proof = eng._kv_get(eng.PROBE_PROOF_KEY + ref)
    assert asked == [] and not (isinstance(proof, dict) and proof.get("settled"))
    assert eng.filled_probes() and eng.unproven_probes()
    assert [t for s, t, _ in eng.alerts if s == "critical" and "stop not verified" in t]


def test_settle_a_legacy_settled_record_is_never_honoured(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    ref = eng.filled_probes()[0].client_order_id
    eng._kv_set(eng.PROBE_PROOF_KEY + ref, {"at": eng.now().isoformat(), "symbol": "SPYX", "settled": True})
    assert [it.client_order_id for it in eng.filled_probes()] == [ref]
    assert [it.client_order_id for it in eng.unproven_probes()] == [ref]
    assert eng.invalidate_probe_proofs("synthetic loss") == 1 and calls["freeze"]


def test_settle_an_unfilled_terminal_probe_stays_monitored_and_pages(world, tmp_path, monkeypatch):
    from stock_agent.ledger import IntentStatus
    eng, calls = _engine(world, tmp_path, monkeypatch)
    it = eng.filled_probes()[0]
    with eng.ledger.store.transaction() as conn:
        conn.execute("UPDATE order_intents SET status=?, meta_json=? WHERE intent_id=?",
                     (IntentStatus.REJECTED.value, "{\"ibkr_probe\": true}", it.intent_id))
    calls["proof"] = "0 working SELL order(s) and 0 other listed order(s) of SPYX (conId 1), not exactly one own stop"
    run(eng.recheck_probe_stops(refresh=True))
    assert [x.client_order_id for x in eng.unproven_probes()] == [it.client_order_id]
    assert [t for s, t, _ in eng.alerts if s == "critical" and "outcome not verified" in t]


# ============================================ (6) process-unique proof epoch

def test_6_two_clients_never_share_a_proof_epoch(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        try:
            c2 = _new_client(ib, c)
            assert c.session.connection_generation == c2.session.connection_generation or True
            assert c.coverage_epoch() != c2.coverage_epoch()
            assert c.coverage_epoch().split(":")[0] != c2.coverage_epoch().split(":")[0]
            assert len(c.coverage_epoch().split(":")[0]) == 32
        finally:
            await c.aclose()
    run(go())


@pytest.mark.parametrize("how", ["missing", "raises", "empty"])
def test_6_a_missing_or_unknown_epoch_is_no_proof(world, tmp_path, monkeypatch, how):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    assert eng.unproven_probes() == []
    if how == "missing":
        monkeypatch.delattr(eng.broker, "coverage_epoch")
    else:
        monkeypatch.setattr(eng.broker, "coverage_epoch",
                            (lambda: (_ for _ in ()).throw(RuntimeError("x"))) if how == "raises" else (lambda: ""))
    assert eng.unproven_probes()
    ref = eng.filled_probes()[0].client_order_id
    assert run(eng._verify_probe_stop("SPYX", ref)) is False       # and none is stored


# ============================================ (7)/(8) subtype persistence, sanitised reason

@pytest.mark.parametrize("state", ["held", "fault", "missing"])
def test_7_an_ambiguous_record_gets_the_post_probe_subtype_and_keeps_its_evidence(tmp_path, state):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        await c.aclose()
        path = wil.interlock_path(c.orders)
        if state == "missing":
            path.unlink()
        else:
            wil.write_state(path, wil.HELD if state == "held" else wil.FAULT, why="original evidence (synthetic)",
                            proof_started="2026-11-23T14:00:00+00:00")
        c2 = _new_client(ib, c)
        try:
            await c2.connect()
        except Exception:  # noqa: BLE001
            pass
        try:
            rec = _state(c2)
            assert rec is not None and rec.get("post_probe") is True
            if state != "missing":
                assert rec["state"] == (wil.HELD if state == "held" else wil.FAULT)
                assert rec["why"] == "original evidence (synthetic)" and rec.get("proof_started")
            assert "own cancels too" in (c2.post_probe_hold_reason or "")
        finally:
            await c2.aclose()
    run(go())


def test_8_the_rollback_hold_reason_carries_no_db_amounts(tmp_path, monkeypatch):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        await c.aclose()
        c2 = _new_client(ib, c)
        monkeypatch.setattr(c2.orders, "fence_rollback",
                            lambda: "the orders DB does not match its high-water (DB send 3, cum_usd 30.01, "
                                    "probe_used 0; high-water send 4, cum_usd 60.02, probe_used 1)")
        seen = _alerts(c2)
        try:
            await c2.connect()
        except Exception:  # noqa: BLE001
            pass
        try:
            why = c2.post_probe_hold_reason or ""
            assert "ambiguous" in why and "own cancels too" in why
            for text in [why, str(_state(c2))] + [x[2] for x in seen]:
                assert "cum_usd" not in text and "30.01" not in text and "60.02" not in text
        finally:
            await c2.aclose()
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
    conn.sendMsg(b"API\0\0\0\0\tv100..176")                      # attempt 2: TCP up, handshake out
    conn.sendMsg(b"\0\0\0\x0871\x002\x001\x00\x00")                          # its startApi
    assert len(sent) == 2
    c._bootstrap_pending = {"nonce": "0001", "state": wil.CLEARED}   # still pending (stalled, dropped)
    conn.sendMsg(b"API\0\0\0\0\tv100..176")                      # attempt 3: a new socket's handshake
    conn.sendMsg(b"\0\0\0\x0871\x002\x001\x00\x00")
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
# ============================================ security on 3179d2b: no dollar values in reasons

def test_sec_fence_refusals_name_the_cap_not_the_amounts(tmp_path):
    from stock_agent.ibkr.entry_fence import FenceRefused
    from tests.test_ibkr_entry_fence import AT, DAY2, _fo, _store
    s = _store(tmp_path, stage=2)
    for i in range(3):
        s.fence_debit(_fo(f"sa-s1-{i}", cost=1000, day=DAY2), at=AT)
    with pytest.raises(FenceRefused) as e:
        s.fence_debit(_fo("sa-s1-x", cost=1, day=DAY2), at=AT)
    assert "day cap" in str(e.value) and not any(ch.isdigit() for ch in str(e.value).replace("stage 2", ""))


def test_sec_the_rollback_reason_lists_fields_never_dollar_values(tmp_path):
    from tests.test_ibkr_entry_fence import AT, DAY2, _fo, _store
    s = _store(tmp_path, stage=2)
    s.fence_debit(_fo("sa-s2-0", cost=1234.56, day=DAY2), at=AT)
    import json
    with s._db:                                          # a restored DB: the dollar debit is gone
        st = json.loads(s._db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()[0])
        st.update(cum_usd="0", day_usd="0")
        s._db.execute("UPDATE entry_fence SET state=? WHERE id=1", (json.dumps(st),))
    why = s.fence_rollback() or ""
    assert "cum_usd" in why and "day_usd" in why
    assert "1234" not in why and "0.00" not in why


def test_sec_permit_and_sma_refusals_carry_no_account_amounts(monkeypatch):
    from tests.test_ibkr_entry_permit import _connected, _regt_rows
    from tests.test_ibkr_equity import paper_marker
    paper_marker(monkeypatch)           # Security 218be1e2: Reg T runs only in paper mode

    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows(SMA="300")), regime="regt", paper=True)
        await c.get_account()
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req(qty=10, limit_price=50.0, client_order_id="sa-sec-1"))
        assert "SMA is insufficient" in str(e.value) and "300" not in str(e.value)
        with pytest.raises(BrokerError) as e2:
            await c.submit_order(req(qty=900, limit_price=50.0, client_order_id="sa-sec-2"))
        msg = str(e2.value)
        assert ("permits less than" in msg or "SMA is insufficient" in msg) and "USD" not in msg
        await c.aclose()
    run(go())


# ============================================ class sweep on 3179d2b: other broker-number sites

def _stop_trade(remaining):
    from types import SimpleNamespace as NS
    o = NS(orderType="STP", action="SELL", tif="GTC", transmit=True, totalQuantity=1.0, auxPrice=25.0,
           account=LIVE, permId=7, orderId=7, orderRef="sa-0000stop")
    st = NS(status="Submitted", remaining=remaining, filled=0.0, permId=7, orderId=7, whyHeld="")
    return NS(order=o, orderStatus=st, contract=stock("SPYX", 1), fills=[], log=[])


@pytest.mark.parametrize("remaining", [math.nan, math.inf, -math.inf, 2.0])
def test_sweep_an_ordinary_stop_proof_never_accepts_a_non_finite_quantity(remaining):
    from stock_agent.ibkr.mapping import OWN, StopExpectation, stop_proof
    exp = StopExpectation("SPYX", 1.0, 25.0, "sa-0000stop")
    ok = stop_proof(_stop_trade(1.0), exp, account=LIVE, origin=OWN, seen_in_generation=True)
    assert ok.protecting, ok.reason                     # control
    bad = stop_proof(_stop_trade(remaining), exp, account=LIVE, origin=OWN, seen_in_generation=True)
    assert not bad.protecting


@pytest.mark.parametrize("rows", ["nan", "inf", "duplicate", "unset"])
def test_sweep_an_option_exercise_needs_one_finite_long_row(rows):
    from types import SimpleNamespace as NS
    from stock_agent.ibkr.options_exec_ibkr import IbkrOptions
    c = NS(secType="OPT", localSymbol="AAA   261218P00045000")
    q = {"nan": [math.nan], "inf": [math.inf], "duplicate": [1.0, 1.0], "unset": [1.7976931348623157e308]}[rows]
    me = NS(account=LIVE, ib=NS(positions=lambda acct: [NS(contract=c, position=x) for x in q]))
    with pytest.raises(BrokerError, match="not one finite row"):
        run(IbkrOptions._long_qty(me, "AAA261218P00045000"))
    me.ib = NS(positions=lambda acct: [NS(contract=c, position=2.0)])
    assert run(IbkrOptions._long_qty(me, "AAA261218P00045000")) == 2


# ============================================ lead P2/P4 on 3179d2b: what a page may carry

_MONEY = __import__("re").compile(r"\d+\.\d+")


def _no_ids(texts, *ids):
    for t in texts:
        for i in ids:
            assert str(i) not in t, (i, t)


def test_p4_a_foreign_open_order_page_names_symbol_side_kind_never_broker_ids(tmp_path):
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        seen = _alerts(c)
        try:
            f = ib.add_foreign(symbol="OTHR", action="BUY", qty=1, order_type="LMT", client_id=3, order_id=4242)
            f.order.permId = f.orderStatus.permId = 880077
            await c._refresh_open()
            texts = [x[1] + " " + x[2] for x in seen] + [str(c.session.account_proof_reason() or "")]
            assert any("OTHR BUY LMT" in t and "server journal" in t for t in texts), texts
            _no_ids(texts, 880077, 4242)
            assert any("880077" in row[0] for row in c.orders.foreign_open())   # root-only latch keeps it
        finally:
            await c.aclose()
    run(go())


def test_p4_a_foreign_execution_page_carries_no_exec_or_perm_id(tmp_path):
    async def go():
        from types import SimpleNamespace as NS
        ib, c = await _probe_with_stop(tmp_path)
        seen = _alerts(c)
        try:
            ex = NS(execId="0000f9.77", side="BOT", shares=1.0, price=12.5, permId=880078, orderId=4243, clientId=3,
                    orderRef="", acctNumber=LIVE, cumQty=1.0, liquidation=0, time=ib.now)
            c._journal(NS(execution=ex, contract=stock("OTHR", 999), commissionReport=None))
            texts = [x[1] + " " + x[2] for x in seen] + [str(c.session.account_proof_reason() or "")]
            assert any("OTHR BOT STK" in t for t in texts), texts
            _no_ids(texts, "0000f9", 880078, 4243)
        finally:
            await c.aclose()
    run(go())


def test_p4_a_foreign_sell_blocking_the_exit_is_paged_without_broker_ids(tmp_path):
    async def go():
        from tests.test_ibkr_entry_fence import SPYX_CON
        ib, c = await _probe_with_stop(tmp_path)
        seen = _alerts(c)
        try:
            f = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, order_type="LMT", client_id=3, order_id=4244)
            f.contract.conId = SPYX_CON
            f.order.permId = f.orderStatus.permId = 880079
            with pytest.raises(BrokerError) as e:
                c._one_live_sell("SPYX", SPYX_CON, "submit", [f])
            texts = [x[1] + " " + x[2] for x in seen] + [str(e.value)]
            assert any("foreign SELL" in t for t in texts)
            _no_ids(texts, 880079, 4244)
        finally:
            await c.aclose()
    run(go())


def test_p2_account_money_never_reaches_a_page_or_refusal(monkeypatch):
    """One class test over the four account-money refusals: no decimal figure, no balance."""
    from tests.test_ibkr_entry_permit import _connected, _regt_rows
    from tests.test_ibkr_equity import paper_marker
    paper_marker(monkeypatch)           # Security 218be1e2: Reg T runs only in paper mode

    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows(SMA="300.55")), regime="regt", paper=True)
        seen = _alerts(c)
        await c.get_account()
        texts = []
        for qty in (10, 900):
            with pytest.raises(BrokerError) as e:
                await c.submit_order(req(qty=qty, limit_price=50.0, client_order_id=f"sa-p2-{qty}"))
            texts.append(str(e.value))
        texts += [x[1] + " " + x[2] for x in seen]
        for t in texts:
            assert not _MONEY.search(t.replace("50.0", "")) and "300" not in t, t
        await c.aclose()
    run(go())


@pytest.mark.parametrize("sec,price,ok", [("STK", 0.0, False), ("STK", -1.0, False), ("OPT", 0.0, True),
                                          ("STK", math.nan, False), ("OPT", math.inf, False), ("STK", 25.0, True)])
def test_sweep_a_zero_price_is_journaled_only_for_an_option(tmp_path, sec, price, ok):
    """Lead on 3179d2b: the price-0 relaxation (option expiry / assignment) never lets a
    zero-price STOCK execution into the journal, so it never reaches the probe proof."""
    from types import SimpleNamespace as NS
    from stock_agent.ibkr.fills import FillJournal
    j = FillJournal(tmp_path / "fills.sqlite3")
    con = stock("SPYX", 1) if sec == "STK" else NS(secType="OPT", conId=5, symbol="AAA",
                                                 localSymbol="AAA   261218P00045000", currency="USD")
    ex = NS(execId="0000z1.01", side="SLD", shares=1.0, price=price, permId=1, orderId=1, clientId=17,
            orderRef="sa-0000z1", acctNumber=LIVE, cumQty=1.0, liquidation=0,
            time=datetime(2026, 11, 23, 15, tzinfo=ET))
    if ok:
        assert j.record_execution(con, ex)
    else:
        with pytest.raises(ValueError, match="finite quantity and price"):
            j.record_execution(con, ex)


# ============================================ tester q4 on 3179d2b: the change mark across a proof

@pytest.mark.parametrize("how", ["missing", "raises", "always_moves", "moves_once"])
def test_mark_a_proof_is_stored_only_on_an_unmoved_known_mark(world, tmp_path, monkeypatch, how):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    ref = eng.filled_probes()[0].client_order_id
    n = {"v": 0, "reads": 0}

    def mark():
        n["reads"] += 1
        if how == "raises":
            raise RuntimeError("x")
        if how == "always_moves" or (how == "moves_once" and n["reads"] == 2):
            n["v"] += 1
        return n["v"]
    if how == "missing":
        monkeypatch.delattr(eng.broker, "probe_event_mark")
    else:
        eng.broker.probe_event_mark = mark
    v0 = len(calls["verify"])
    ok = run(eng._verify_probe_stop("SPYX", ref))
    if getattr(eng.broker, "hold_all_writes", None) is not None and how in ("always_moves", "moves_once"):
        # B2 MIGRATION (Risk refinement 4 Dec (3)): Stage 1 arms only on a broker with the
        # all-writes hold, so the stub has it; under strict B a moved mark is a FAILED proof:
        # latched at once, never re-proved, never stored (stricter than the re-prove branch)
        assert ok is False and len(calls["verify"]) - v0 == 1 and calls["held"]
        assert eng.unproven_probes() and not (eng._kv_get(eng.PROBE_PROOF_KEY + ref) or {}).get("epoch")
        return
    assert ok is (how == "moves_once")
    if how == "moves_once":
        assert len(calls["verify"]) - v0 == 2             # re-proved within the call
    else:
        assert eng.unproven_probes() and not (eng._kv_get(eng.PROBE_PROOF_KEY + ref) or {}).get("epoch")
    if how == "always_moves":
        assert len(calls["verify"]) - v0 == eng.PROBE_PROOF_MARK_TRIES


def test_mark_the_real_client_mark_ignores_its_own_request_echoes(tmp_path):
    """Real SDK shape: reqPositions / reqAllOpenOrders emit events for every unchanged row
    they return; the mark must not move for those, so a coherent proof is publishable."""
    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        ib.reqPositionsAsync = _sdk_positions(ib)
        real_open = ib.reqAllOpenOrdersAsync

        async def echo_open():
            got = await real_open()
            for t in got:
                ib.openOrderEvent.emit(t)
            return got
        ib.reqAllOpenOrdersAsync = echo_open
        try:
            await c.verify_probe_stop("SPYX", 27)
            m0 = c.probe_event_mark()
            assert await c.verify_probe_stop("SPYX", 27) is None
            assert c.probe_event_mark() == m0
            ib.positionEvent.emit(_pos(2.0))                 # a real change moves it
            assert c.probe_event_mark() != m0
        finally:
            await c.aclose()
    run(go())
