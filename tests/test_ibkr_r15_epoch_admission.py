"""Risk BLOCK on 87bed7f + lead/risk rulings (4 Dec 2026) and tester T1-T3: the epoch
admission end to end, on the REAL dress script and the bot's real start path.

- risk (1): nothing may move between the first proof read and the durable CAS; a foreign
  order inserted while the last request is in flight holds (dress and bot).
- risk (2): never-admitted is read from the epoch's original artefacts.
- risk (3): a final socket gate after the durable save and before placeOrder.
- rulings (a)-(d), (4): 45-min non-renewable provenance, no direct CLEAN arm, a pre-probe
  generation change re-proves inside the original window or holds.
- T2: every CAS names its expected prior state and nonce; T3: only a positively classified
  transport-only failure before the first proof request leaves the record unchanged.
Synthetic data only (U0000001, 0000-padded ids).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.test_ibkr_bootstrap_interlock import DB, _boot, _epoch, _rec, dress  # noqa: F401
from tests.test_ibkr_entry_fence import _alerts, _exit
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_equity import _gateway_marker, make, run  # noqa: F401

pytestmark = [pytest.mark.real_interlock, pytest.mark.real_admission]
NOW = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)


def _p(data):
    return data / (DB + ".write-interlock")


def _foreign_in_proof(monkeypatch):
    """Insert a foreign BUY while the PROOF's reqExecutions is in flight (after its open-order
    read), with no event: only a final re-read can see it."""
    from stock_agent.ibkr.client import IbkrClient

    real, hit = IbkrClient._req, {"n": 0}

    async def req(self, fn, name, *a, **k):
        got = await real(self, fn, name, *a, **k)
        if name == "reqExecutions" and self._proof_dispatched and not hit["n"]:
            hit["n"] += 1
            self.ib.add_foreign(symbol="SPYX", action="BUY", qty=1, order_type="LMT", client_id=0, order_id=1)
        return got
    monkeypatch.setattr(IbkrClient, "_req", req)
    return hit


@pytest.fixture
def foreign_in_proof(monkeypatch):
    return _foreign_in_proof(monkeypatch)


# ================================================================ risk (1) coherence

def test_a_foreign_buy_during_the_last_request_refuses_the_dress_clear(tmp_path, dress, foreign_in_proof):
    data = _epoch(tmp_path)
    before = _p(data).read_bytes()
    rc, out, rows = dress(data)
    assert foreign_in_proof["n"] == 1 and rc == 1 and rows["clear_bootstrap"]["cleared"] is False
    assert _p(data).read_bytes() == before


def test_a_foreign_buy_during_the_last_request_holds_the_bot_start(tmp_path, dress, monkeypatch):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    hit = _foreign_in_proof(monkeypatch)                       # after the clear

    async def go():
        ib, c, seen = await _boot(data)
        try:
            assert hit["n"] == 1 and "open_orders 1" in _rec(_p(data))["why"]
            assert c._interlock_hold and not c._interlock_armed
            assert _rec(_p(data))["state"] == wil.HELD and _rec(_p(data))["prior"] == wil.CLEARED
            assert any(lvl == "critical" and "write interlock" in t for lvl, t, _b in seen)
        finally:
            await c.aclose()
            c.orders.close()
        assert _rec(_p(data))["state"] == wil.HELD              # no clean-on-close fallback
    run(go())


def test_the_provenance_expiring_between_the_proof_and_the_cas_holds(tmp_path, dress, monkeypatch):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    real, calls = wil.provenance_expired, {"n": 0}

    def late(rec, now):
        calls["n"] += 1
        return real(rec, now) if calls["n"] == 1 else "the bootstrap clear expired (test, at the CAS)"
    monkeypatch.setattr(wil, "provenance_expired", late)

    async def go():
        ib, c, _seen = await _boot(data)
        try:
            assert calls["n"] >= 2 and not c._interlock_armed
            assert _rec(_p(data))["state"] == wil.HELD and "expired" in _rec(_p(data))["why"]
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


# ================================================================ risk (2) never-admitted

def _closed_history(db):
    s = SqliteOrderStore(db)
    s.reserve_intent("sa-entry-0001", Decimal("100"), Decimal("0"), at=NOW)
    s.resolve_intent("sa-entry-0001", why="test", at=NOW)
    s.close()


def _id_map_only(db):
    s = SqliteOrderStore(db)
    s.record_intent("sa-entry-0001", client_id=17, submitted_at=NOW)
    s.close()


@pytest.mark.parametrize("case", ["incomplete_init_auto_db", "closed_history", "id_map_only"])
def test_the_dress_refuses_an_epoch_that_is_not_never_admitted(tmp_path, dress, case):
    if case == "incomplete_init_auto_db":
        data = tmp_path / "data"
        data.mkdir()
        wil.write_state(_p(data), wil.BOOTSTRAP, by="operator", epoch_id="0" * 15 + "1", init_complete=False)
        SqliteOrderStore(data / DB).close()                      # as the scheduler's auto-create
    else:
        data = _epoch(tmp_path)
        (_closed_history if case == "closed_history" else _id_map_only)(data / DB)
    assert wil.never_admitted(data / DB, _rec(_p(data)))
    before = _p(data).read_bytes()
    rc, out, rows = dress(data)
    assert rc == 1 and rows["clear_bootstrap"]["cleared"] is False and _p(data).read_bytes() == before


@pytest.mark.parametrize("case", ["closed_history", "id_map_only"])
def test_history_added_after_the_clear_holds_the_bot_start(tmp_path, dress, case):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    (_closed_history if case == "closed_history" else _id_map_only)(data / DB)

    async def go():
        ib, c, _seen = await _boot(data)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            assert "never-admitted" in _rec(_p(data))["why"]
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


# ================================================================ rulings (a)(d)(4), T1-T3

def test_a_clean_record_without_an_epoch_is_never_armed_in_production(tmp_path):
    p = tmp_path / (DB + ".write-interlock")
    wil.write_state(p, wil.CLEAN, by="someone")                  # the old direct-arm shape

    async def go():
        ib, c = make()
        ib.positions = []
        c.orders = SqliteOrderStore(tmp_path / DB)
        assert await c.connect()
        try:
            assert not c._interlock_armed and _rec(p)["state"] == wil.HELD
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_a_gateway_restart_between_the_clear_and_the_first_start_still_arms(tmp_path, dress):
    """Sequence steps 2-3: the clear's Gateway A is gone; a new Gateway (new fake, new
    connection generation) inside the 45 min re-proves and arms; provenance is kept."""
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    cleared = _rec(_p(data))

    async def go():
        ib, c, _seen = await _boot(data)                         # a fresh fake ib = Gateway restart
        try:
            rec = _rec(_p(data))
            assert c._interlock_armed and rec["state"] == wil.RUNNING
            assert all(rec[k] == cleared[k] for k in wil.IMMUTABLE)
        finally:
            await c.aclose()
            c.orders.close()
        rec = _rec(_p(data))
        assert rec["state"] == wil.CLEAN and all(rec[k] == cleared[k] for k in wil.IMMUTABLE)
    run(go())


@pytest.mark.parametrize("expired", [False, True])
def test_a_generation_change_before_the_probe_re_proves_or_holds(tmp_path, dress, monkeypatch, expired):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def go():
        ib, c, _seen = await _boot(data)
        try:
            assert c._interlock_armed
            if expired:
                monkeypatch.setattr(wil, "provenance_expired", lambda rec, now: "expired (test)")
            c.session.connection_generation += 1                 # as a reconnect, reconciled
            await c._positions()      # LR7 v2: as the new generation's resync reads, before it is reconciled
            c.session.reconciled_generation = c.session.connection_generation
            await c._on_reconciled_admission(c.session.connection_generation)
            rec = _rec(_p(data))
            if expired:
                assert not c._interlock_armed and rec["state"] == wil.HELD and rec["prior"] == wil.RUNNING
            else:
                assert c._interlock_armed and rec["state"] == wil.RUNNING, (c._interlock_hold, rec)
                assert c._armed_gen == c.session.connection_generation
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_t1_a_malformed_cleared_binding_is_durable_held_and_never_raises(tmp_path, dress):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    rec = json.loads(_p(data).read_text())
    rec["binding"] = ["not", "a", "dict"]
    _p(data).write_text(json.dumps(rec))

    async def go():
        ib, c, seen = await _boot(data)
        try:
            assert _rec(_p(data))["state"] == wil.HELD and not c._interlock_armed
            assert any(lvl == "critical" for lvl, _t, _b in seen)
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


@pytest.mark.parametrize("state", [wil.HELD, wil.FAULT, wil.CLEARED, wil.BOOTSTRAP])
def test_t2_close_never_overwrites_a_record_it_does_not_own(tmp_path, dress, state):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def go():
        ib, c, _seen = await _boot(data)
        assert c._interlock_armed
        wil.write_state(_p(data), state, by="someone else", why="test")
        await c.aclose()
        c.orders.close()
        assert _rec(_p(data))["state"] == state and _rec(_p(data))["by"] == "someone else"
    run(go())


def test_t2_a_cas_needs_the_expected_prior_state_and_the_nonce(tmp_path):
    p = tmp_path / "x.write-interlock"
    rec = wil.write_state(p, wil.RUNNING, epoch_id="0" * 15 + "1")
    with pytest.raises(RuntimeError):
        wil.cas(p, rec["nonce"], wil.CLEAN, expect=wil.CLEARED)            # wrong prior state
    with pytest.raises(RuntimeError):
        wil.cas(p, "0" * 16, wil.CLEAN, expect=wil.RUNNING)                # wrong nonce
    with pytest.raises(RuntimeError):
        wil.cas(p, rec["nonce"], wil.CLEAN, expect=wil.RUNNING, epoch_id="0" * 15 + "2")   # immutable
    assert wil.cas(p, rec["nonce"], wil.CLEAN, expect=wil.RUNNING)["epoch_id"] == "0" * 15 + "1"


def test_t3_a_transport_only_failure_leaves_the_record_and_the_retry_keeps_the_window(tmp_path, dress):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    before = _p(data).read_bytes()
    cleared = _rec(_p(data))

    async def go():
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        ib.fail_connect = 99
        c.orders = SqliteOrderStore(data / DB)
        seen = _alerts(c)
        assert not await c.connect()
        assert _p(data).read_bytes() == before and not c._interlock_armed     # unchanged
        assert any(lvl == "warning" and "start proof not begun" in t for lvl, t, _b in seen)
        await c.aclose()
        c.orders.close()
        rec = _rec(_p(data))                    # Risk C2: the exact unproved candidate is burned
        assert rec["state"] == wil.HELD and rec.get("bootstrap_burned") is True and rec.get("retired") is True
        assert all(rec.get(k) == cleared.get(k) for k in wil.IMMUTABLE)
        ib2, c2, _s = await _boot(data)                                       # the retry: never arms
        try:
            assert not c2._interlock_armed and _rec(_p(data))["state"] == wil.HELD
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_t3_a_failure_after_the_proof_began_is_durable_held(tmp_path, dress):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    def tweak(ib):
        async def boom(*a, **k):
            raise ConnectionResetError("synthetic reset mid-proof")
        ib.reqAllOpenOrdersAsync = boom

    async def go():
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        tweak(ib)
        c.orders = SqliteOrderStore(data / DB)
        await c.connect()
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
        finally:
            await c.aclose()
            c.orders.close()
        assert _rec(_p(data))["state"] == wil.HELD
    run(go())


# ================================================================ risk (3) final socket gate

def test_order_gate_uses_the_release_held_result(tmp_path, dress):
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def go():
        ib, c, _seen = await _boot(data)
        try:
            assert c._interlock_armed
            c._release_held = lambda: "held (test)"
            with pytest.raises(BrokerError, match="write interlock"):
                c._order_gate("submit")
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_a_hold_after_the_durable_save_stops_the_sell_before_placeorder(tmp_path, dress):
    """Risk (3): the record is replaced with HELD after _record_intent's durable save (on
    start B: start A runs read_only and closes CLEAN first, risk da1 (2))."""
    from tests.test_ibkr_bootstrap_interlock import _phase_marker

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def a():
        _ib, c, _s = await _boot(data)
        assert c._interlock_armed
        await c.aclose()
        c.orders.close()
    run(a())

    async def go():
        from tests.test_ibkr_equity import own_lot

        _phase_marker(data)
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        c.orders = SqliteOrderStore(data / DB)
        assert await c.connect() and c._interlock_armed
        own_lot(c, ib, 29)
        real = c.orders.record_send

        def then_held(*a, **k):
            got = real(*a, **k)
            wil.write_state(_p(data), wil.HELD, by="someone else", why="test")
            return got
        c.orders.record_send = then_held
        try:
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-0001"))
            assert ib.placed == []
            assert "sa-exit-0001" in c.orders.open_sell_intents()              # reservation kept
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


# ================================================================ the Stage-1 sequence, end to end

def _operator(data, *argv):
    import io

    from tests import test_ibkr_operator as t

    env = t.Env.__new__(t.Env)
    env.dir, env.config, env.stage, env.lot = data, t.SimpleNamespace(DATA_DIR=data, BROKER="ibkr"), 1, 0
    env.clients, env.alerts, env.alert_factories = [], t.Alerts(), 0
    out = io.StringIO()
    code = t.op.main(list(argv), config=env.config, client_factory=env.factory, alert_factory=env._alerts,
                     settings_factory=env.settings, out=out)
    return code, json.loads(out.getvalue()) if out.getvalue().strip() else None


def _a_then_b(tmp_path, dress):
    """Steps 1-7: init, dress clear, paused A re-proof, graceful CLEAN, offline ticket +
    declare-resubmit-off, then Gateway B (a new fake) and B's full re-proof."""
    from tests import test_ibkr_operator as t

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    cleared = _rec(_p(data))

    async def a():
        ib, c, _s = await _boot(data)
        assert c._interlock_armed
        await c.aclose()
        c.orders.close()
    run(a())
    assert _rec(_p(data))["state"] == wil.CLEAN
    code, body = _operator(data, "--by", "operator", *t._probe())
    assert code == 0, body
    code, body = _operator(data, "--by", "operator", "declare-resubmit-off")
    assert code == 0, body
    rec = _rec(_p(data))
    assert rec["state"] == wil.CLEAN and rec["bound_ticket"]["epoch_id"] == rec["epoch_id"]
    assert all(rec[k] == cleared[k] for k in wil.IMMUTABLE)
    return data


def test_the_stage_1_sequence_arms_b_with_the_bound_ticket(tmp_path, dress):
    data = _a_then_b(tmp_path, dress)

    async def b():
        ib, c, _s = await _boot(data)                            # Gateway B: a new fake ib
        try:
            rec = _rec(_p(data))
            assert c._interlock_armed and rec["state"] == wil.RUNNING and rec["bound_ticket"]
        finally:
            await c.aclose()
            c.orders.close()
    run(b())


def test_a_spent_ticket_is_never_replayed(tmp_path, dress):
    data = _a_then_b(tmp_path, dress)
    import sqlite3

    con = sqlite3.connect(str(data / DB))                         # as a consumed probe (synthetic)
    st = json.loads(con.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()[0])
    st["probe_used"] = True
    con.execute("UPDATE entry_fence SET state=? WHERE id=1", (json.dumps(st),))
    con.commit()
    con.close()

    async def b():
        ib, c, _s = await _boot(data)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
            why = _rec(_p(data))["why"]                 # risk on 335cbf1 (1): a consumed probe holds at load
            assert "spent" in why or "probe was sent on this orders DB" in why or "a probe may have been sent" in why
            assert _rec(_p(data)).get("post_probe") is True
        finally:
            await c.aclose()
            c.orders.close()
    run(b())


def test_a_ticket_not_bound_to_this_epoch_holds_b(tmp_path, dress):
    data = _a_then_b(tmp_path, dress)
    rec = json.loads(_p(data).read_text())
    rec["bound_ticket"] = {**rec["bound_ticket"], "sha256": "0" * 64}
    _p(data).write_text(json.dumps(rec))

    async def b():
        ib, c, _s = await _boot(data)
        try:
            assert not c._interlock_armed and _rec(_p(data))["state"] == wil.HELD
        finally:
            await c.aclose()
            c.orders.close()
    run(b())


@pytest.mark.parametrize("void", ["none", "event", "generation", "stale", "probe_ttl"])
def test_the_probe_current_proof_is_void_after_any_event_or_change(tmp_path, dress, monkeypatch, void):
    """Ruling (2): at the probe send the same generation and nonce, a CURRENT coherent flat
    proof <= 60 s (never the cached inventory); an optional probe-time TTL (off by default)."""
    data = _a_then_b(tmp_path, dress)

    async def b():
        ib, c, _s = await _boot(data)
        try:
            cur, why = await c._probe_current_proof()
            assert why is None and cur["inv"]["ok"]
            gen = c.session.connection_generation
            if void == "event":
                c._on_signal()                                    # e.g. an openOrder / position event
            elif void == "generation":
                gen += 1
            elif void == "stale":
                cur["inv"]["t0_mono"] -= 61
            elif void == "probe_ttl":
                monkeypatch.setattr(wil, "PROBE_TTL_S", 0)
            got = c._probe_current_check({"current": cur}, "sa-probe-0001", gen)
            assert (got is None) == (void == "none"), got
        finally:
            await c.aclose()
            c.orders.close()
    run(b())


def test_the_probe_needs_an_epoch_armed_process(tmp_path, dress):
    data = _a_then_b(tmp_path, dress)

    async def b():
        ib, c, _s = await _boot(data)
        try:
            c._epoch_armed = False
            cur, why = await c._probe_current_proof()
            assert cur is None and "not armed by a full proof" in why
        finally:
            await c.aclose()
            c.orders.close()
    run(b())


@pytest.mark.parametrize("event", ["openOrderEvent", "orderStatusEvent", "execDetailsEvent",
                                   "commissionReportEvent", "positionEvent", "updatePortfolioEvent"])
def test_each_inventory_event_inside_the_proof_holds_and_says_the_inventory_changed(tmp_path, dress, monkeypatch,
                                                                                     event):
    """Lead (1)(2) 4 Dec: every event the coherence window counts, emitted on the fake IB
    during the proof's last request, voids it; the HELD why and the page name the change."""
    from stock_agent.ibkr.client import IbkrClient

    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    real, hit = IbkrClient._req, {"n": 0}

    async def req(self, fn, name, *a, **k):
        got = await real(self, fn, name, *a, **k)
        if name == "reqExecutions" and self._proof_dispatched and not hit["n"]:
            hit["n"] += 1
            mine = [h for h in getattr(self.ib, event).handlers if getattr(h, "__func__", None)
                    is IbkrClient._on_signal]                 # subscribed: the coherence counter
            assert mine
            for h in mine:
                h(object())
        return got
    monkeypatch.setattr(IbkrClient, "_req", req)

    async def go():
        ib, c, seen = await _boot(data)
        try:
            rec = _rec(_p(data))
            assert hit["n"] == 1 and rec["state"] == wil.HELD and "changed during the proof" in rec["why"]
            assert any(lvl == "critical" and "changed during the proof" in b for lvl, _t, b in seen)
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_a_reconnect_through_the_session_resync_re_proves_and_stays_armed(tmp_path, dress):
    """LR7 v2: the session reconciles a new generation only after the client's resync has read
    positions on it, so the re-proof's own positions read finds this generation's known
    positions and does not count. Without that read the re-proof holds (see the test above)."""
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0

    async def go():
        ib, c, _seen = await _boot(data)
        try:
            assert c._interlock_armed
            gen0, known0 = c.session.connection_generation, c._pos_known[0]
            assert known0 == gen0
            c.session._bump("test reconnect")                    # the session's own generation change
            assert c.session.reconciled_generation != c.session.connection_generation
            await c.session._resync()                            # resync reads, then the reconciled callbacks
            gen = c.session.connection_generation
            rec = _rec(_p(data))
            assert gen == gen0 + 1 and c.session.reconciled_generation == gen
            assert c._interlock_armed and rec["state"] == wil.RUNNING, (c._interlock_hold, rec)
            assert c._armed_gen == gen and c._pos_known[0] == gen
        finally:
            await c.aclose()
            c.orders.close()
    run(go())
