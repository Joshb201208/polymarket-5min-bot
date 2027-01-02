"""Risk on c30a336 (R3, R4, R5): the re-armed run's pre-release wire policy, the read-only
re-arm confirmation under the deliberate holds, and the restart cut after the checkpoint
commit. Synthetic fixtures only (no real ids, accounts or prices)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from stock_agent import stage2_pause
from stock_agent.broker import BrokerError, OrderRequest
from stock_agent.ibkr import entry_lock
from stock_agent.ibkr import rearm_release as rr
from stock_agent.ibkr import stage2_risk as real_s2
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_rearm_release import _db, _request, _running
from tests.test_ibkr_stage2_bracket import _leg, _pause_action, run, s2  # noqa: F401

VETO = "a re-armed run sends no broker write"
AFTER = "after the attended release too and with any grant"


def _epoch(c) -> Path:
    return Path(c.orders._hw).parent


def _deployed_holds(c):
    """As deployed through the first-entry confirmation: both pause markers, no grant, deploy hold
    (the deploy hold is the operator's: the bot never reads it, R10)."""
    epoch = _epoch(c)
    assert _pause_action(epoch, "hold") == 0
    (stage2_pause.ROOT / "data" / "deploy-hold").write_text("hold\n")
    assert all(p.exists() for p in stage2_pause._markers(epoch)) and not (epoch / stage2_pause.GRANT).exists()
    assert stage2_pause.broker_hold_reason(c.orders, c.settings) == stage2_pause.HELD


def _sell():
    return OrderRequest(symbol="SPYX", side="sell", qty=1, type="market", time_in_force="day",
                        client_order_id="sa-x-1", position_intent="sell_to_close")


SENT: list[str] = []


def _pause_clock(monkeypatch, c):
    """The pause module's wall clock, running, on the client's (synthetic) clock."""
    from datetime import datetime, timezone
    off = c.now() - datetime.now(timezone.utc)
    monkeypatch.setattr(stage2_pause, "_now", lambda: datetime.now(timezone.utc) + off)


def _grant(c, nonce=None, *, minutes=20):
    """The operator's external grant (host script): hold first, then a fresh release; with
    ``nonce`` the R9 bound form (--rearm-release). Returns the pause CLI's exit code."""
    epoch = _epoch(c)
    assert _pause_action(epoch, "hold") == 0
    end = (stage2_pause._now() + stage2_pause.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _pause_action(epoch, "release", "--expires", end, *(["--rearm-release", nonce] if nonce else []))


def _bound_format_grant(c, nonce):
    """An old R9 bound-format grant: the CLI refuses --rearm-release now (R12), so it is the
    real CLI's ordinary grant with the two R9 fields added by hand."""
    gpath = _epoch(c) / stage2_pause.GRANT
    assert _grant(c, nonce) == 1 and not gpath.exists()
    assert _grant(c) == 0
    g = json.loads(gpath.read_text())
    gpath.write_text(json.dumps(dict(g, rearm_release=nonce, rearm_until=g["expires"])) + "\n")
    gpath.chmod(0o600)


def _fenced(c, op, *args, **kw):
    """The common fenced path every order-affecting SDK call takes (the wire boundary)."""
    return c._send_fenced(op, lambda *a: SENT.append(op), *args, **kw)


async def _attempt(ib, c, kind):
    stop = _leg(ib, "-sl")
    if kind == "sell":                       # a closing SELL of the held position, at the fenced path
        return _fenced(c, "submit", None, None)
    if kind == "stop_cancel":                # the public own-cancel of the native stop
        return await c.cancel_order(str(stop.order.orderId))
    if kind == "stop_modify":                # a stop raise / modify (placeOrder, same id)
        return _fenced(c, "replace", stop.contract, stop.order)
    if kind == "stop_resize":
        return _fenced(c, "replace", stop.contract, stop.order)
    if kind == "cancel_working_entries":     # its own exact cancels
        return _fenced(c, "cancel", stop.order, token={"msg": 4})
    if kind == "reducing_raw_order":        # the desk's own send-time check (options_exec_ibkr)
        return c.session.require_write("submit_raw_order", risk_reducing=True)
    if kind == "option_close":
        return c.session.require_write("option_close", risk_reducing=True)
    if kind == "socket_gate":
        return c._socket_gate(None, "submit", risk_reducing=True)
    raise AssertionError(kind)


KINDS = ["sell", "stop_cancel", "stop_modify", "stop_resize", "cancel_working_entries", "reducing_raw_order",
         "option_close", "socket_gate"]


@pytest.mark.parametrize("kind", KINDS)
def test_r3_every_write_class_is_refused_at_the_wire_until_release_and_grant(tmp_path, monkeypatch, s2, kind):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        _pause_clock(monkeypatch, c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        SENT.clear()
        placed, cancelled = len(ib.placed), list(ib.cancelled)
        with pytest.raises(BrokerError, match=VETO):
            await _attempt(ib, c, kind)
        assert len(ib.placed) == placed and ib.cancelled == cancelled and SENT == []   # nothing on the wire
        assert wil.read_record(path)[0]["state"] == wil.RUNNING                 # refused, not latched
        # the attended release passes; the external grant is still absent: still refused
        nonce = _request(path)["nonce"]
        assert (await rr.process(c))["outcome"] == "released"
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, kind)
        assert len(ib.placed) == placed and ib.cancelled == cancelled and SENT == []
        # R12 (Option X): an ordinary valid grant never opens it ...
        assert _grant(c) == 0
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, kind)
        assert len(ib.placed) == placed and ib.cancelled == cancelled and SENT == []
        # ... nor an old bound-format grant: never sent, for the life of the run
        _bound_format_grant(c, nonce)
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, kind)
        assert c._rearm_wire_veto("test", log=False)
        assert len(ib.placed) == placed and ib.cancelled == cancelled and SENT == []
        assert wil.read_record(path)[0]["state"] == wil.RUNNING                 # refused, not latched
        await c.aclose()
    run(go())


def test_r3_the_native_stop_stays_at_the_broker_untouched(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        stop = _leg(ib, "-sl")
        before = (stop.order.orderId, stop.order.totalQuantity, stop.order.auxPrice, stop.orderStatus.status)
        SENT.clear()
        for kind in ("stop_cancel", "stop_modify", "stop_resize"):
            with pytest.raises(BrokerError, match=VETO):
                await _attempt(ib, c, kind)
        for kind in ("sell", "stop_modify"):                    # the public paths: refused, nothing sent
            with pytest.raises(BrokerError):
                await (c.submit_order(_sell()) if kind == "sell"
                       else c.bracket_modify("SPYX", leg="stop", price=41.0, last_price=50.0))
        assert SENT == [] and not ib.placed[len(ib.placed):]
        assert (stop.order.orderId, stop.order.totalQuantity, stop.order.auxPrice, stop.orderStatus.status) == before
        assert stop.order.orderId not in ib.cancelled
        await c.aclose()
    run(go())


# --- R4: the read-only re-arm confirmation under the deliberate holds ----------------------


def test_r4_the_rearm_confirmation_tolerates_exactly_the_deliberate_holds(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)   # its own suite
        assert c.rearm_confirm_scope()
        assert real_s2._confirm_blocks(c) == []                  # pauses, no grant, wire hold, rearm_admission
        # none of them was lifted
        assert stage2_pause.broker_hold_reason(c.orders, c.settings) == stage2_pause.HELD
        assert "rearm_admission" in c.session.entry_blocks and c._rearm_wire_veto("t", log=False)
        assert "rearm_admission" in wil.read_freezes(wil.freeze_path(c.orders))
        # outside the re-arm scope the same holds refuse
        c._rearm_released = True
        assert not c.rearm_confirm_scope()
        assert any("Stage 2 entries held" in b for b in real_s2._confirm_blocks(c))
        await c.aclose()
    run(go())


@pytest.mark.parametrize("other", ["entry_lock", "freeze", "entry_block", "loss", "interlock_hold", "epoch"])
def test_r4_every_other_refusal_stays(tmp_path, monkeypatch, s2, other):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        assert real_s2._confirm_blocks(c) == []
        if other == "entry_lock":
            monkeypatch.setattr(entry_lock, "reason", lambda p: "the operator entry lock (test)")
        elif other == "freeze":
            c.freeze_entries("bracket_echo", "an unrelated freeze (test)")
        elif other == "entry_block":
            c.session.block_entries("account_proof", "not proven (test)", "t", "t")
        elif other == "loss":
            monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: "the loss latch (test)")
        elif other == "interlock_hold":
            monkeypatch.setattr(c, "_release_held", lambda: "write interlock held (test)")
        elif other == "epoch":                                   # not the canonical epoch: still held
            monkeypatch.setattr(stage2_pause, "ROOT", tmp_path / "elsewhere")
        assert real_s2._confirm_blocks(c) != []
        await c.aclose()
    run(go())


# --- R5: the cut after the checkpoint commit, and the deployed sequence ---------------------


def _real_tables(s2, monkeypatch):
    """The orders store's Stage 2 tables as the real module keeps them (the s2 fixture's
    stand-in otherwise has none): the checkpoint transaction below is the real one."""
    for name in ("ensure", "rollback_guard", "stamp", "_log", "_iso", "_dec", "FILLED"):
        monkeypatch.setattr(s2, name, getattr(real_s2, name), raising=False)


def test_r5a_a_crash_after_the_checkpoint_commit_before_the_receipt_needs_a_fresh_re_arm(
        tmp_path, monkeypatch, s2):
    """The checkpoint/audit DB transaction (s2_first_settle: settled_at, evidence, the
    first_settled row) commits and the process dies before the result receipt (confirm
    result row and file) and before any admission release. The restart: the original
    reservation is neither reset nor counted twice, no stale confirm or release request is
    replayed, no broker write, the durable admission stays held, and only a fresh attended
    re-arm and a new explicit release lift it."""
    from datetime import datetime, timedelta

    from stock_agent.ibkr import first_confirm as fc
    from tests.test_ibkr_rearm import _readback, _rearm, _restart
    from tests.test_ibkr_rearm_release import DAY, FIRST, NOW

    async def go():
        _real_tables(s2, monkeypatch)
        ib, c, path, clock = await _running(tmp_path, monkeypatch, first=False)
        _deployed_holds(c)
        issued = datetime.fromisoformat(c._rearm_issued_at)
        before = (issued - timedelta(hours=1)).isoformat()

        def seed(db):                        # the original first reservation, filled, released
            db.execute("INSERT INTO s2_res (ref, symbol, con_id, qty, cost, ny_day, at, first, status, filled_qty,"
                       " filled_all_in, released_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (FIRST, "SPYX", 1340, "1", "50", DAY.isoformat(), before, 1, "Filled", "1", "50", before))
            db.execute("INSERT INTO s2_first (id, ref, cost, at) VALUES (1,?,?,?)", (FIRST, "50", before))
        c.orders._s2_tx(seed)
        db = _db(path)
        fc.request(db, ref=FIRST, ny_day=DAY, by="operator", now=NOW)
        creq = fc.read_request(fc.path_for_db(db))[0]
        assert c.orders.s2_confirm_claim(creq, at=NOW)
        ev = {"by": "operator", "status": "Filled", "filled_qty": "1", "filled_all_in": "50",
              "protection": "protected", "symbol": "SPYX", "con_id": "1340", "parent_id": "1", "stop_id": "3",
              "stop_perm": "9", "stop_remaining": "1", "position": "1", "generation": "1", "nonce": creq["nonce"]}
        assert c.orders.s2_first_settle(FIRST, ev, at=NOW, expect={"status": "Filled", "filled_qty": "1",
                                                                     "released_at": before})
        # ---- the cut: committed; no s2_confirm_finish, no result file, no release; the process dies
        _request(path)                                        # a release request was also waiting
        assert fc.status(db)["result"] is None and rr.status(_db(path))["result"] is None
        res0 = c.orders.s2_reservations(open_only=False)
        first0 = c.orders.s2_first_record()
        placed, cancelled = len(ib.placed), list(ib.cancelled)
        # ---- the next process (another owner): nothing from the dead run carries over
        monkeypatch.setattr(wil, "owner_id", lambda pid=None: {"boot": "b-next", "start": 2})
        for k, v in (("_interlock_nonce", None), ("_armed_from", None), ("_rearm_token", None),
                     ("_rearm_digest", None), ("_rearm_released", False),
                     ("_arm_gen_bound", False)):
            setattr(c, k, v)
        _restart(c)
        got = c._on_reconciled_admission(c.session.connection_generation)
        if got is not None:
            await got
        assert not c._interlock_armed
        assert "rearm_admission" in wil.read_freezes(wil.freeze_path(c.orders))       # durable, held
        assert (await rr.process(c) or {}).get("outcome") != "released"                 # never replayed
        assert (await fc.process(c) or {}).get("outcome") != "discharged"
        assert "rearm_admission" in wil.read_freezes(wil.freeze_path(c.orders))
        assert c.orders.s2_reservations(open_only=False) == res0                        # not reset / recounted
        rec1 = c.orders.s2_first_record()
        assert rec1["settled_log"] == first0["settled_log"] and len(rec1["settled_log"]) == 1
        assert rec1["settled_at"] == first0["settled_at"]
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        # ---- only a fresh attended re-arm (new token) and a new explicit release
        wil.hold_all_writes(path, by="operator", reason="restart: re-arm again (test)")
        spent = wil.read_record(path)[0].get("rearm_spent") or []
        await _rearm(c, path, readback=await _readback(c))
        tok = wil.read_record(path)[0]["rearm"]["token_id"]
        assert tok not in spent
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        assert wil.read_record(path)[0]["state"] == wil.RUNNING and "rearm_admission" in c.session.entry_blocks
        clock[0] = NOW + timedelta(minutes=2)
        nonce = _request(path, now=NOW + timedelta(minutes=1))["nonce"]
        res = await rr.process(c)
        assert res["outcome"] == "released" and res["nonce"] == nonce, res
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        await c.aclose()
    run(go())


def test_r5b_the_deployed_sequence_end_to_end_with_the_real_holds(tmp_path, monkeypatch, s2):
    """Both pause markers, the deploy hold and no grant are present from before the re-arm
    to the release; the re-arm, the start's re-proof, the read-only confirmation and the
    attended release all pass under them; no broker write before the release and the grant."""
    from tests.test_ibkr_rearm import _held, _readback, _rearm, _restart
    from tests.test_ibkr_rearm_release import NOW, _first, _permit, _s2mod

    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        _deployed_holds(c)
        placed, cancelled = len(ib.placed), list(ib.cancelled)
        got = await _rearm(c, path, readback=await _readback(c))
        assert got["state"] == wil.REARMED
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        assert wil.read_record(path)[0]["state"] == wil.RUNNING and c._interlock_armed
        assert "rearm_admission" in c.session.entry_blocks
        # the read-only confirmation sees no blocker other than the deliberate holds
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)   # its own suite
        assert c.rearm_confirm_scope() and real_s2._confirm_blocks(c) == []
        with pytest.raises(BrokerError, match=VETO):
            await _attempt(ib, c, "stop_cancel")
        # the release (proof inputs as stand-ins; their own suites prove them)
        stage2_risk = _s2mod()
        monkeypatch.setattr(c, "now", lambda: NOW + stage2_pause.timedelta(minutes=1))
        monkeypatch.setattr(stage2_risk, "first_entry_block", lambda client: None)
        _first(c, monkeypatch)

        async def account():
            c.session.permit = _permit(c)
        monkeypatch.setattr(c, "get_account", account)

        async def snap(client):
            return real_s2.Snapshot(at=NOW, equity=None, settled_usd=None, gross_long=None)
        monkeypatch.setattr(stage2_risk, "snapshot", snap)
        monkeypatch.setattr(stage2_risk, "loss_latch_reason", lambda client: None)
        nonce = _request(path)["nonce"]
        res = await rr.process(c)
        assert res["outcome"] == "released" and res["nonce"] == nonce, res
        # every deliberate hold is still there; writes still wait for the grant
        assert stage2_pause.broker_hold_reason(c.orders, c.settings) == stage2_pause.HELD
        assert (stage2_pause.ROOT / "data" / "deploy-hold").exists()
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, "stop_cancel")
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        await c.aclose()
    run(go())


# --- R8: the original re-arm connection, through the actual reconciled reconnect ----------


async def _reconnect(ib, c):
    """A real drop and reconnect of the fake socket: the session's own reconnect, its resync
    and the reconciled callback (_on_reconciled_admission), as on the Gateway."""
    ib.disconnect()
    assert await c.connect()


@pytest.mark.parametrize("when", ["before_confirm", "before_release", "before_grant"])
def test_r8_a_reconciled_reconnect_voids_the_re_armed_run(tmp_path, monkeypatch, s2, when):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        _pause_clock(monkeypatch, c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        assert c.rearm_confirm_scope() and real_s2._confirm_blocks(c) == []
        conn0, placed, cancelled = c._rearm_conn0, len(ib.placed), list(ib.cancelled)
        nonce = None
        if when == "before_grant":
            nonce = _request(path)["nonce"]
            assert (await rr.process(c))["outcome"] == "released"
        await _reconnect(ib, c)
        gen = c.session.connection_generation
        assert (gen, c.session.transport_seq) != conn0
        assert c._armed_gen == gen                 # the callback rewrote the armed generation ...
        assert c._rearm_conn0 == conn0             # ... never the re-arm's own binding
        assert wil.read_record(path)[0]["state"] == wil.RUNNING
        # the read-only confirmation is out of scope: every deliberate hold counts again
        assert not c.rearm_confirm_scope() and real_s2._confirm_blocks(c) != []
        if when != "before_grant":
            _request(path)
            res = await rr.process(c)
            assert res["outcome"] == "refused" and "connection changed since the re-arm" in res["reason"], res
            assert "rearm_admission" in c.session.entry_blocks
        else:                                      # a grant changes nothing either
            assert _grant(c) == 0
            assert "connection changed since the re-arm" in (c._rearm_wire_veto("t", log=False) or "")
            with pytest.raises(BrokerError):
                await _attempt(ib, c, "stop_cancel")
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        await c.aclose()
    run(go())


# --- R9 -> R12: no grant binds or opens a re-armed run -------------------------------------


def test_r12_the_pause_cli_refuses_a_bound_grant_and_the_result_keeps_its_window(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        _pause_clock(monkeypatch, c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        assert _grant(c, "a" * 32) == 1                       # before any release: refused
        nonce = _request(path)["nonce"]
        assert (await rr.process(c))["outcome"] == "released"
        result = rr.status(_db(path))["result"]
        assert result["nonce"] == nonce and result["until"]      # the one window, as a record
        assert _grant(c, nonce) == 1                          # the exact successful nonce: refused too
        assert not (_epoch(c) / stage2_pause.GRANT).exists()
        assert all(p.exists() for p in stage2_pause._markers(_epoch(c)))   # the hold is left as it was
        assert not hasattr(stage2_pause, "rearm_grant_gap")
        await c.aclose()
    run(go())


# --- R10: the read-only confirmation tolerates only the positively verified deliberate state


R10_CASES = ["grant_present", "grant_garbage", "marker_missing", "marker_malformed", "marker_foreign",
             "marker_untrusted", "marker_symlink", "origin_malformed", "mutex_failure"]


@pytest.mark.parametrize("case", R10_CASES)
def test_r10_anything_but_the_deliberate_hold_state_refuses(tmp_path, monkeypatch, s2, case):
    import json
    import os

    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        epoch = _epoch(c)
        assert stage2_pause.rearm_confirm_hold(c.orders, c.settings) is None and real_s2._confirm_blocks(c) == []
        glob, mine = stage2_pause._markers(epoch)
        if case == "grant_present":
            (epoch / stage2_pause.GRANT).write_text(json.dumps({"event": "release"}) + "\n")
        elif case == "grant_garbage":
            (epoch / stage2_pause.GRANT).write_bytes(b"\x00not json")
        elif case == "marker_missing":
            mine.unlink()
        elif case == "marker_malformed":
            mine.write_text("{not json\n")
        elif case == "marker_foreign":
            mine.write_text(json.dumps({"state": "hold", "by": "someone else"}) + "\n")
        elif case == "marker_untrusted":
            os.chmod(mine, 0o666)
        elif case == "marker_symlink":
            raw = mine.read_bytes()
            other = tmp_path / "elsewhere-marker"
            other.write_bytes(raw)
            mine.unlink()
            mine.symlink_to(other)
        elif case == "origin_malformed":
            (epoch / stage2_pause.ORIGIN).write_text("{}\n")
        elif case == "mutex_failure":
            def broken(*a, **kw):
                raise RuntimeError("mutex (test)")
            monkeypatch.setattr(wil, "mutex", broken)
        assert stage2_pause.rearm_confirm_hold(c.orders, c.settings) == stage2_pause.HELD
        assert any("Stage 2 entries held" in b or "could not be checked" in b for b in real_s2._confirm_blocks(c))
        await c.aclose()
    run(go())


def test_r10_the_deploy_hold_is_not_a_bot_side_input(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        deploy = stage2_pause.ROOT / "data" / "deploy-hold"
        with_it = (stage2_pause.rearm_confirm_hold(c.orders, c.settings), real_s2._confirm_blocks(c))
        deploy.unlink()
        assert (stage2_pause.rearm_confirm_hold(c.orders, c.settings), real_s2._confirm_blocks(c)) == with_it
        assert with_it == (None, [])
        await c.aclose()
    run(go())


# --- R11 (R5b on the real tables): the actual confirmation under the deployed holds --------


def test_r11_the_deployed_sequence_runs_the_real_confirmation_then_the_release(tmp_path, monkeypatch):
    """No Stage 2 stand-in: the real stage2_risk tables and checkpoint. The first entry
    filled in an earlier session; the emergency stop held every write; under both pauses,
    the deploy hold and no grant: the reviewed re-arm, the start's re-proof, then the actual
    confirm-first-entry path (request file, durable claim, the real checkpoint and audit
    commit, result file, matching nonce), and only then the attended release and the bound
    external grant. No broker write until both."""
    from datetime import datetime, timedelta, timezone

    import tests.ibkr_mini_fake as f
    from stock_agent.ibkr import first_confirm as fc
    from stock_agent.ibkr.bracket import Protection
    from tests.test_ibkr_first_confirm import _shim_evidence
    from tests.test_ibkr_rearm import _readback, _rearm, _restart
    from types import SimpleNamespace

    from tests.test_ibkr_stage2_bracket import _fill_parent, _position, _s2_client, _send
    from tests.test_ibkr_stage2_risk import DAY1, _t

    monkeypatch.setattr(f, "NOW", _t(DAY1, 9, 35).replace(year=2026, month=11, day=24))

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await c.get_account()                        # envelope + reconciled: the session baseline
        await _send(c)
        _fill_parent(ib, c)                          # journalled, received fill; the stop working
        c.fills.record_commission(SimpleNamespace(execId="0000fp.01", commission=1.0, currency="USD"))
        _position(ib, 1)
        if not hasattr(c, "bracket_evidence"):
            _shim_evidence(c, monkeypatch)
        p, why, _latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED, why
        ref = "sa-b-1"
        assert c.orders.s2_first()["ref"] == ref and c.orders.s2_first()["settled_at"] is None
        # the release night is a later New York session than the first entry (one Stage 2
        # entry per session): the original reservation's session and time, one day earlier
        def earlier(db):
            for table in ("s2_res", "s2_first"):
                (at,) = db.execute(f"SELECT at FROM {table} WHERE ref=?", (ref,)).fetchone()
                at = (datetime.fromisoformat(at) - timedelta(days=1)).isoformat()
                db.execute(f"UPDATE {table} SET at=? WHERE ref=?", (at, ref))
            (day0,) = db.execute("SELECT ny_day FROM s2_res WHERE ref=?", (ref,)).fetchone()
            db.execute("UPDATE s2_res SET ny_day=? WHERE ref=?",
                       ((datetime.fromisoformat(day0) - timedelta(days=1)).date().isoformat(), ref))
        c.orders._s2_tx(earlier)
        # the emergency stop: every write durably HELD (as _held, on this real-table client)
        path = wil.interlock_path(c.orders)
        if c.orders.get_state(wil.EPOCH_KEY) is None:
            c.orders.put_state(wil.EPOCH_KEY, "e" * 16, at=datetime.now(timezone.utc))
        rec = wil.read_record(path)[0]
        if rec.get("epoch_id") != c.orders.get_state(wil.EPOCH_KEY):
            rec = wil.cas(path, rec["nonce"], rec["state"], expect=rec["state"],
                          epoch_id=c.orders.get_state(wil.EPOCH_KEY))
        if "binding" not in rec:
            wil.cas(path, rec["nonce"], rec["state"], expect=rec["state"], binding=c.bootstrap_binding())
        wil.hold_all_writes(path, by="test", reason="emergency stop (test)")
        c.rearm_consumer = True
        _deployed_holds(c)
        placed, cancelled = len(ib.placed), list(ib.cancelled)
        # 1. re-arm and the start's re-proof, under the holds
        assert (await _rearm(c, path, readback=await _readback(c)))["state"] == wil.REARMED
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        assert wil.read_record(path)[0]["state"] == wil.RUNNING and "rearm_admission" in c.session.entry_blocks
        if c._last_capital_cb is not None:            # the post-fill settle delay has passed
            c._last_capital_cb -= 30
        # 2. the actual confirmation: request file -> durable claim -> checkpoint/audit -> result
        db = Path(str(c.orders._hw).removesuffix(".hw"))
        day = fc.ny_day_of(c.now())
        creq = fc.request(db, ref=ref, ny_day=day, by="operator", now=c.now())
        got = await fc.process(c)
        st = fc.status(db)
        assert got is not None and got["outcome"] == "discharged", (got, st)
        assert got["nonce"] == creq["nonce"] == st["result"]["nonce"] and st["discharged"] and st["pending"] is None
        (row,) = [x for x in c.orders.s2_confirms() if x["outcome"] == "discharged"]
        assert row["ref"] == ref and row["by"] == "operator"
        first = c.orders.s2_first_record()
        assert first["settled_at"] is not None and first["evidence"]["nonce"] == creq["nonce"]
        assert [r["detail"] for r in first["settled_log"]] == [first["evidence"]]
        # every deliberate hold is still there; nothing went to the broker
        assert stage2_pause.broker_hold_reason(c.orders, c.settings) == stage2_pause.HELD
        assert (stage2_pause.ROOT / "data" / "deploy-hold").exists()
        assert "rearm_admission" in c.session.entry_blocks and c._rearm_wire_veto("t", log=False)
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        # 3. only then the attended release (the original reservation and its settlement). The
        # mini fake serves no portfolio marks: the one broker input given here is the mark
        monkeypatch.setattr(ib, "portfolio", lambda account="": [
            SimpleNamespace(contract=SimpleNamespace(conId=1340), marketValue=50.0)])
        assert c._rearm_first_gap((await c.rearm_inventory())[0]) is None
        _pause_clock(monkeypatch, c)                 # the grant's clock on the synthetic one
        nonce = rr.request(db, ny_day=day, by="operator", owner_authorization="owner approves the release (test)",
                           now=c.now(), session_until=c.now() + timedelta(hours=2), first_ref=ref)["nonce"]
        res = await rr.process(c)
        assert res is not None and res["outcome"] == "released" and res["nonce"] == nonce, res
        assert rr.status(db)["result"]["nonce"] == nonce
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, "stop_cancel")
        # 4. R12 (Option X): no grant opens it; the run ends with nothing sent
        assert _grant(c, nonce) == 1 and _grant(c) == 0
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, "stop_cancel")
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        await c.aclose()
    run(go())


# --- R12 (lead on 706a020, Option X): a re-armed run never sends a broker write ----------


def _sink(c):
    """The final physical sink with one fenced call in flight (the raw frame path)."""
    from tests.test_ibkr_hold_all_writes import _inflight, place_frame
    sent: list[bytes] = []
    tok = _inflight(c, place_frame(), op="replace")
    c._wire_fence(place_frame(), sent.append)
    c._wire_inflight = None
    return sent, tok


R12_KINDS = KINDS + ["raw_sink"]


@pytest.mark.parametrize("state", ["before_release", "after_release", "ordinary_grant", "bound_format_grant"])
@pytest.mark.parametrize("kind", R12_KINDS)
def test_r12_every_write_class_is_refused_in_every_state(tmp_path, monkeypatch, s2, kind, state):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        _pause_clock(monkeypatch, c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        if state != "before_release":
            nonce = _request(path)["nonce"]
            assert (await rr.process(c))["outcome"] == "released"
            if state == "ordinary_grant":
                assert _grant(c) == 0
                assert stage2_pause.broker_hold_reason(c.orders, c.settings) is None   # a valid grant
            elif state == "bound_format_grant":
                _bound_format_grant(c, nonce)
        SENT.clear()
        placed, cancelled = len(ib.placed), list(ib.cancelled)
        n0 = c._rearm_refusals
        if kind == "raw_sink":
            sent, tok = _sink(c)
            assert sent == [] and not tok["handed"] and tok.get("rearm_refused") and VETO in tok["sink_refused"]
            rows = [json.loads(x) for x in wil.handed_path(path).read_text().splitlines()]
            assert rows[-1]["kind"] == "sink_refused" and rows[-1]["op"] == "replace"
        else:
            with pytest.raises(BrokerError, match=VETO):
                await _attempt(ib, c, kind)
        assert len(ib.placed) == placed and ib.cancelled == cancelled and SENT == []
        assert c._rearm_refusals == n0 + 1                     # counted once, as an attempt
        # logged only: no latch, no durable hold, the record stays this run's RUNNING one
        assert c._all_writes_latch is None and wil.read_record(path)[0]["state"] == wil.RUNNING
        await c.aclose()
    run(go())


def test_r12_a_probe_changes_nothing(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        _pause_clock(monkeypatch, c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        nonce = _request(path)["nonce"]
        assert (await rr.process(c))["outcome"] == "released"
        _bound_format_grant(c, nonce)
        before = dict(c.__dict__)
        for _ in range(3):
            assert c._rearm_wire_veto("t", log=False) and c._rearm_veto_fn(False)
            assert c.session.write_mode_reason(risk_reducing=True)        # the desk's mode probe
        assert dict(c.__dict__) == before and c._rearm_refusals == 0
        with pytest.raises(BrokerError, match=AFTER):
            await _attempt(ib, c, "stop_cancel")
        assert c._rearm_refusals == 1
        await c.aclose()
    run(go())


def test_r12_a_reconnect_after_the_release_voids_the_run(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        _pause_clock(monkeypatch, c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        _request(path)
        assert (await rr.process(c))["outcome"] == "released"
        assert _grant(c) == 0
        assert c._rearm_wire_veto("t", log=False)                        # a probe first
        conn0 = c._rearm_conn0
        await _reconnect(ib, c)
        assert c._rearm_conn0 == conn0 and (c.session.connection_generation, c.session.transport_seq) != conn0
        placed, cancelled = len(ib.placed), list(ib.cancelled)
        for kind in ("stop_cancel", "sell", "option_close"):
            with pytest.raises(BrokerError, match="connection changed since the re-arm"):
                await _attempt(ib, c, kind)
        assert len(ib.placed) == placed and ib.cancelled == cancelled
        assert c._all_writes_latch is None and wil.read_record(path)[0]["state"] == wil.RUNNING
        await c.aclose()
    run(go())


# --- R13 (Risk on 706a020): the scoped confirmation always checks the deliberate hold -------


@pytest.mark.parametrize("case", ["valid_grant_pauses_absent", "valid_grant_pauses_present", "pauses_absent"])
def test_r13_an_open_state_refuses_the_rearm_confirmation(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _deployed_holds(c)
        monkeypatch.setattr(real_s2, "loss_latch_reason", lambda client: None)
        epoch = _epoch(c)
        assert c.rearm_confirm_scope() and real_s2._confirm_blocks(c) == []
        if case == "pauses_absent":
            assert _grant(c) == 0
            (epoch / stage2_pause.GRANT).unlink()
            assert not any(p.exists() for p in stage2_pause._markers(epoch))
        else:
            assert _grant(c) == 0                # a valid grant from the real pause CLI
            assert stage2_pause.broker_hold_reason(c.orders, c.settings) is None
            if case == "valid_grant_pauses_present":
                raw = (epoch / stage2_pause.GRANT).read_bytes()
                assert _pause_action(epoch, "hold") == 0
                (epoch / stage2_pause.GRANT).write_bytes(raw)
                (epoch / stage2_pause.GRANT).chmod(0o600)
                assert all(p.exists() for p in stage2_pause._markers(epoch))
        assert c.rearm_confirm_scope()           # still the re-arm's own scope ...
        assert stage2_pause.rearm_confirm_hold(c.orders, c.settings) == stage2_pause.HELD
        assert any("Stage 2" in b for b in real_s2._confirm_blocks(c))   # ... and it refuses
        await c.aclose()
    run(go())
