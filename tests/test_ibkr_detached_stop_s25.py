"""Risk S1-S5 and Security S6-S10 on 25c56c4 (31 Dec 2026), the detached-stop round:
S1 an explicit executions tri-state and contiguous raw rows; S2 a same-execId revision is
kept and disqualifying; S3 a linked anchor / automatic pin binds every perm of the read;
S4 D's identity binds the cohort's full rows and the anchor; S5 a good resync then a failed
per-read proof writes nothing; S6 an unfinished evidence clear is never retried; S7 the
audit write is inside STOP / E and no OS error text is printed; S8 D's offline gates run
before any connection; S9 the learn guard's perms; S10 insert-only state keys and the
evidence file reader. Synthetic fixtures only."""

from __future__ import annotations

import json
import os
import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.ibkr import bracket
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests import ibkr_exec_wire
from tests.test_ibkr_detached_stop_proof import _fresh_world
from tests.test_ibkr_detached_stop_store import (_cbf, _ev, _freeze_audit, _group, _probe, _ready, _roll,  # noqa: F401
                                                 _unknown, rolled)
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_real_store_writes import _no_sends, changed, snapshot
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401


@pytest.fixture(autouse=True)
def _exec_wire(monkeypatch):
    ibkr_exec_wire.install(monkeypatch)


def _in_client(w, fn):
    out = []
    _probe(w, after=lambda c: out.append(fn(c)))
    return out[0]


def _state(w, key):
    con = sqlite3.connect(str(w.data / op.ORDER_DB))
    try:
        r = con.execute("SELECT value FROM adapter_state WHERE key=?", (key,)).fetchone()
        return None if r is None else r[0]
    finally:
        con.close()


# --- S1 ------------------------------------------------------------------------------------


def test_s1_not_attempted_and_failed_never_fall_back_to_resync_proof(rolled):
    def go(c):
        g = c.bracket_group("SPYX")
        assert c._exec_proof_gap(c._gen_execs) is None                # resync's own proof is good
        aged = c._anchor_gap(g)[0]
        return (c._cohort_gap(g, None, aged=aged), c._cohort_gap(g, {"failed": "x"}, aged=aged),
                c._cohort_gap(g, c._gen_execs, aged=aged))
    none, failed, own = _in_client(rolled, go)
    assert none == "no completed executions request on this connection"
    assert failed.startswith("this read's executions request did not prove its rows")
    assert own is None                                                 # only when passed explicitly


def test_s1_a_failed_per_read_request_reads_unknown_with_a_good_resync(rolled):
    def go(c):
        async def failing(**kw):
            return [], None, "test: per-read failed"
        assert c._exec_proof_gap(c._gen_execs) is None
        c._exec_proof = failing
        return run(c._group_protection(c.bracket_group("SPYX")))
    _unknown(_in_client(rolled, go), "this read's executions request did not prove its rows")


def test_s1_an_evicted_raw_row_is_no_proof(tmp_path, monkeypatch, s2):
    w, _execs = _fresh_world(tmp_path, monkeypatch, s2)
    def go(c):
        def evict(wr, req):
            del c._raw_exec_log[-1]                    # the bounded log lost the request's last row
        c.ib.exec_wire_extra = evict
        try:
            return run(c._exec_proof())[1:]
        finally:
            c.ib.exec_wire_extra = None
    proof, why = _in_client(w, go)
    assert proof is None and why == "the executions request's raw rows are not contiguous (a row was evicted or lost)"


def test_s1_a_request_row_after_its_end_is_no_proof(tmp_path, monkeypatch, s2):
    w0, _execs = _fresh_world(tmp_path, monkeypatch, s2)
    def go(c):
        w = c.ib.wrapper
        hooked_end = w.execDetailsEnd

        def late(wr, req):
            hooked_end(req)                            # the one End, then a row of the same request
            f = c.ib.executions[0]
            wr.execDetails(req, f.contract, f.execution)
            wr.execDetailsEnd = lambda r: None         # the request's own End is not delivered again
        c.ib.exec_wire_extra = late
        try:
            return run(c._exec_proof())[1:]
        finally:
            c.ib.exec_wire_extra = None
            w.execDetailsEnd = hooked_end
    proof, why = _in_client(w0, go)
    assert proof is None and why == "the executions request's end is not after all of its rows"


# --- S2 ------------------------------------------------------------------------------------


def test_s2_fills_never_overwrite_a_revised_execution(tmp_path):
    from stock_agent.ibkr.fills import FillJournal, RevisionConflict
    j = FillJournal(tmp_path / "f.sqlite3")
    try:
        c = SimpleNamespace(secType="STK", symbol="SPYX", conId=9, currency="USD", localSymbol="SPYX")
        e = SimpleNamespace(execId="0001.01", side="BOT", shares=1.0, price=40.0, permId=500, orderId=1,
                            clientId=7, orderRef="sa-b-1", cumQty=1.0, time="2026-12-30T15:00:00+00:00",
                            liquidation=0, acctNumber="MOCKACCT")
        assert j.record_execution(c, e)
        assert j.record_execution(c, SimpleNamespace(**{**vars(e), "cumQty": 1.0}))      # same row: fine
        for k, v in (("price", 41.0), ("shares", 2.0), ("permId", 501), ("orderRef", "sa-x"), ("liquidation", 1),
                     ("side", "SLD"), ("clientId", 8), ("orderId", 2)):
            with pytest.raises(RevisionConflict):
                j.record_execution(c, SimpleNamespace(**{**vars(e), k: v}))
        z = SimpleNamespace(**{**vars(e), "execId": "0002.01", "permId": 0})
        assert j.record_execution(c, z) and j.record_execution(c, SimpleNamespace(**{**vars(z), "permId": 502}))
        with pytest.raises(RevisionConflict):                          # enriched once; never re-pointed
            j.record_execution(c, SimpleNamespace(**{**vars(z), "permId": 503}))
        (row,) = j.exec_rows(500)
        assert (row["price"], row["shares"], row["order_ref"], row["liquidation"]) == (40.0, 1.0, "sa-b-1", 0)
    finally:
        j.close()


def test_s2_a_same_execid_changed_price_is_kept_recorded_and_disqualifying(tmp_path, monkeypatch, s2):
    """End to end: the real request path and the real stores. The revision (same execId,
    another price) never replaces the journal row; it is recorded by execId and by permId
    (insert-only) and the detached proof refuses, also after the broker's row reverts."""
    from stock_agent.ibkr.client import EXEC_CONFLICT_KEY
    w, execs = _fresh_world(tmp_path, monkeypatch, s2)
    assert _probe(w)[0] == Protection.PROTECTED
    e = execs[0].execution
    eid, perm, price0 = str(e.execId), int(e.permId), float(e.price)
    e.price = price0 + 1
    _unknown(_probe(w), "a revised execution with the same execId is on record")
    con = sqlite3.connect(str(w.data / "ibkr_fills.sqlite3"))
    try:
        assert con.execute("SELECT price FROM execs WHERE exec_id=?", (eid,)).fetchone()[0] == price0
    finally:
        con.close()
    rec = json.loads(_state(w, EXEC_CONFLICT_KEY + "id:" + eid))
    assert rec["old"]["price"] == price0 and rec["new"]["price"] == price0 + 1
    assert _state(w, EXEC_CONFLICT_KEY + f"perm:{perm}") is not None
    e.price = price0                                                  # the broker's row reverts
    _unknown(_probe(w), "a revised execution with the same execId is on record")


def test_s2_an_unsaved_revision_record_holds_every_write(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    w, execs = _fresh_world(tmp_path, monkeypatch, s2)
    real = SqliteOrderStore.put_state_once

    def fail(self, key, value, *, at):
        if key.startswith("exec_conflict:"):
            raise OSError("test: disk")
        return real(self, key, value, at=at)
    monkeypatch.setattr(SqliteOrderStore, "put_state_once", fail)
    faults = []
    real_fault = IbkrClient._interlock_fault

    def fault(self, why):
        faults.append(why)
        return real_fault(self, why)
    monkeypatch.setattr(IbkrClient, "_interlock_fault", fault)
    execs[0].execution.price = float(execs[0].execution.price) + 1
    assert _in_client(w, lambda c: bool(c._interlock_hold))
    assert any("a revised IBKR execution could not be recorded" in f for f in faults), faults


# --- S3 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["ok", "order0", "status_other", "rx_other", "wire_other", "no_rows", "owners",
                                  "zero_learn", "known0"])
def test_s3_a_linked_anchor_binds_every_perm_of_the_read(tmp_path, monkeypatch, s2, case):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)

    def go(c):
        g = c.bracket_group("SPYX")
        cid = int(c.settings.client_id)
        trades, _pos = run(c._bracket_read())
        stop = bracket.find_leg(trades, g["stop_id"], cid)
        known = int(g["stop_perm"])
        if case == "order0":
            stop.order.permId = 0
        elif case == "status_other":
            stop.orderStatus.permId = known + 1
        elif case == "rx_other":
            trades.status_rx[(cid, g["stop_id"])]["perm"] = known + 1
        elif case == "wire_other":
            trades.wire = [{**r, "perm": known + 1} if r.get("order_id") == g["stop_id"] else r for r in trades.wire]
        elif case == "no_rows":
            trades.wire = [r for r in trades.wire if r.get("order_id") != g["stop_id"] and r.get("perm") != known]
        elif case == "owners":
            c.orders.refs_with_perm = lambda p: [g["ref"] + bracket.STOP_SUFFIX, "sa-other"]
        elif case == "zero_learn":
            c._zero_id_learned.add(g["ref"] + bracket.STOP_SUFFIX)
        elif case == "known0":
            known = 0
        return c._linked_perm_gap(stop, trades, g, known)
    got = _in_client(w, go)
    assert (got is None) is (case == "ok"), got


@pytest.mark.parametrize("patched", [False, True])
def test_s3_d_without_the_exact_perms_is_not_strictly_linked(tmp_path, monkeypatch, s2, patched):
    """D on a linked host with no anchor and no evidence: no strict link = refused, nothing written."""
    from stock_agent.ibkr.client import IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    if patched:
        monkeypatch.setattr(IbkrClient, "_linked_perm_gap", lambda self, *a: "test: a perm differs")
    before = snapshot(w)
    code, body = _cbf(w, pin=True)
    if not patched:
        assert code == 0, body                                           # control: the exact perms link
        return
    assert code == 1 and "refused" in body["error"], body                # no strict link: the detached proof is needed
    assert changed(before, snapshot(w)) == []
    _no_sends(w, s2)


def _data_bytes(w):
    """Every durable byte under DATA_DIR (sqlite by logical dump; -wal / -shm and the lock skipped)."""
    from tests.test_ibkr_real_store_writes import _dump
    return {str(f.relative_to(w.data)): _dump(f) if f.name.endswith(".sqlite3") else f.read_bytes()
            for f in sorted(w.data.rglob("*")) if f.is_file() and not f.name.endswith(("-wal", "-shm"))
            and f.name != op.LOCK_FILE}


@pytest.mark.parametrize("case", ["control", "status_rx"])
def test_s3_the_automatic_pin_needs_every_perm_of_its_linked_read(tmp_path, monkeypatch, s2, case):
    """Lead M17 on 32c3f93: the sending process's automatic first pin (sent_here) on a read
    that is LINKED and passes the learn guard and the OCA echo check, but where the received
    raw orderStatus perm is not the durable stop perm (a raw open-order row perm is already
    refused earlier, by pin_oca): nothing pinned, no anchor, no
    durable change. The control pins and anchors."""
    from dataclasses import replace as dreplace

    from stock_agent import stage2_pause
    from stock_agent.ibkr.client import PERM_PROV_KEY, IbkrClient
    from datetime import timedelta
    from tests.test_ibkr_equity import make
    from tests.test_ibkr_real_store_writes import World
    from tests.test_ibkr_stage2_bracket import _fill_parent, _pause_action, _send, pdt_ready

    async def no_ack_pin(self, ref):
        return None
    monkeypatch.setattr(IbkrClient, "_pin_at_ack", no_ack_pin)
    w = World(tmp_path, monkeypatch)

    async def go():
        ib, c = make()
        w.ib = ib
        c.orders = w.store()
        c.settings = c.session.settings = dreplace(c.settings, expected_regime="margin_no_borrow", entry_stage=2)
        ib.positions = []
        assert await c.connect()
        await c.get_account()
        await c.entry_stage_action(by="operator", set_stage=2)
        ib.status_on_listing = True
        assert _pause_action(w.data, "install-hold", "--install-id", "test-install") == 0
        end = (stage2_pause._now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert _pause_action(w.data, "release", "--expires", end) == 0
        pdt_ready(c, ib, w.data, monkeypatch)
        c.reconcile_freeze_reason = lambda: None
        c.order_state_unknown_reason = lambda: None
        c.reconcile_symbol_block = lambda symbol, con_id=0: None
        await _send(c)
        _fill_parent(ib, c)
        g = c.bracket_group("SPYX")
        assert g["oca_seen"] == ""                                             # the ack pin is off
        read = await c._bracket_read()
        trades, cid, known = read[0], int(c.settings.client_id), int(g["stop_perm"])
        assert known > 0
        if case == "status_rx":
            trades.status_rx[(cid, g["stop_id"])]["perm"] = known + 1
        before = _data_bytes(w)
        why = c._first_pin(g, bracket.BracketGroup.from_row(g), trades, sent_here=True)
        after = _data_bytes(w)
        oca = c.bracket_group("SPYX")["oca_seen"]
        anchor = c.orders.get_state(PERM_PROV_KEY + g["ref"] + bracket.STOP_SUFFIX)
        await c.aclose()
        c.orders.close()
        c.fills.close()
        return why, oca, anchor, changed(before, after)
    why, oca, anchor, diff = run(go())
    if case == "control":
        assert why is None and oca and json.loads(anchor)["mode"] == "linked", (why, oca, anchor)
    else:
        assert why == ("the stop's permanent ids on this read are not all its durable permanent id "
                       "(nothing pinned)"), why
        assert oca == "" and anchor is None and diff == []
    if case == "control":
        assert diff                                                     # the control's pin and anchor are durable


# --- S4 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("col, val", [("client_id", 99), ("api_order_id", 99), ("order_ref", "sa-x"), ("side", "sell"),
                                      ("liquidation", 1), ("exec_time", "2026-12-29T15:00:00+00:00"),
                                      ("received_at", "2026-12-29T15:00:00+00:00")])
def test_s4_the_clear_identity_binds_each_cohort_field(rolled, col, val):
    def go(c):
        g = c.bracket_group("SPYX")
        a = c._clear_identity(g)
        perm = int(g["parent_fill"]["perm"])
        c.fills._db.execute(f"UPDATE execs SET {col}=? WHERE perm_id=?", (val, perm))
        return a != c._clear_identity(g)
    assert _in_client(rolled, go)


def test_s4_the_clear_identity_binds_the_anchor(rolled):
    def go(c):
        g = c.bracket_group("SPYX")
        a = c._clear_identity(g)
        c.orders._db.execute("UPDATE adapter_state SET value='{}' WHERE key LIKE 'perm_prov:%'")
        return a[:-1] == c._clear_identity(g)[:-1], a[-1] != c._clear_identity(g)[-1]
    assert _in_client(rolled, go) == (True, True)


def test_s4_an_anchor_written_between_evaluate_and_commit_refuses_before_the_audit(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.client import PERM_PROV_KEY, IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    real = IbkrClient._d_evaluate

    async def ev(self, **kw):
        d = await real(self, **kw)
        self.orders.put_state_once(PERM_PROV_KEY + d["g"]["ref"] + bracket.STOP_SUFFIX, "{}", at=self.now())
        return d
    monkeypatch.setattr(IbkrClient, "_d_evaluate", ev)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "anchor changed before the clear" in body["error"], body
    assert _freeze_audit(w) == ([], None) and _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def test_s4_the_final_readback_needs_the_exact_expected_anchor(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.client import PERM_PROV_KEY, IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)

    def other(self, g, mode, **extra):              # "saved" but not the intended bytes
        self.orders.put_state_once(PERM_PROV_KEY + g["ref"] + bracket.STOP_SUFFIX, '{"mode":"legacy"}',
                                   at=self.now())
        return None
    monkeypatch.setattr(IbkrClient, "_put_anchor", other)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "STOPPED" in body["error"] and "E_REQUIRED" in body["error"], body
    assert "the provenance anchor" in body["error"]
    audit, _ = _freeze_audit(w)
    assert [r["state"] for r in audit] == ["stopped"]
    assert wil.read_freezes(w.data / (op.ORDER_DB + ".entry-freeze"))          # the freeze is kept
    _no_sends(w, s2)


# --- S5 ------------------------------------------------------------------------------------


def test_s5_a_good_resync_then_a_failed_per_read_proof_writes_nothing(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.client import PERM_PROV_KEY, IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    real = IbkrClient._exec_proof
    seen = []

    async def per_read_fails(self, *, strict=False):
        f, p, why = await real(self, strict=strict)
        seen.append((strict, p is not None))
        return (f, p, why) if strict else (f, None, "test: per-read failed")
    monkeypatch.setattr(IbkrClient, "_exec_proof", per_read_fails)
    before = snapshot(w)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "did not prove its rows" in body["error"], body
    assert (True, True) in seen and any(not s for s, _ok in seen)      # resync good, the read failed
    assert changed(before, snapshot(w)) == []                         # no audit, pin, anchor or freeze change
    assert _freeze_audit(w) == ([], None) and _group(w)["oca_seen"] == ""
    assert _state(w, PERM_PROV_KEY + "sa-b-1" + bracket.STOP_SUFFIX) is None
    monkeypatch.setattr(IbkrClient, "_exec_proof", real)
    assert _probe(w)[0] == Protection.UNKNOWN                          # unpinned: nothing qualifies re-arm / start
    _no_sends(w, s2)


# --- S7 ------------------------------------------------------------------------------------


def test_s7_a_failed_audit_write_is_stop_e_with_no_os_text(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    real = wil._write

    def fail(path, body):
        if str(path).endswith("-audit"):
            raise OSError(5, "Input/output error", "/srv/private/path")
        return real(path, body)
    monkeypatch.setattr(wil, "_write", fail)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "STOPPED" in body["error"] and "E_REQUIRED" in body["error"], body
    assert "OSError" in body["error"] and "/srv/private" not in body["error"] and "Input/output" not in body["error"]
    assert _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def test_s7_the_operator_prints_an_os_error_by_its_type_only(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.client import IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)

    async def boom(self, **kw):
        raise OSError(5, "Input/output error", "/srv/private/path")
    monkeypatch.setattr(IbkrClient, "clear_bracket_freeze", boom)
    code, body = _cbf(w, pin=True)
    assert code == 1 and body["error"] == "OSError", body


# --- S8 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["evidence_field", "pending_stopped", "freeze_hash", "not_held"])
def test_s8_an_offline_refusal_never_connects(tmp_path, monkeypatch, s2, case):
    from stock_agent.ibkr.client import IbkrClient
    from tests.test_ibkr_detached_stop_store import _evidence, _pending
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    extra = _ev(w)
    if case == "evidence_field":
        extra = ["--evidence", _evidence(w, stop_order_id=999)]
    elif case == "pending_stopped":
        _pending(w, stopped="test")
        _freeze_audit(w)
        audit, _ = _freeze_audit(w)
        wil._write(wil.freeze_audit_path(w.data / (op.ORDER_DB + ".entry-freeze")),
                   [{**audit[0], "state": "stopped"}])
    elif case == "freeze_hash":
        fpath = w.data / (op.ORDER_DB + ".entry-freeze")
        frozen = wil.read_freezes(fpath)
        frozen["bracket_unprotected"] += " (changed)"
        wil.write_freezes(fpath, frozen)
    elif case == "not_held":
        monkeypatch.setattr(wil, "all_writes_held", lambda rec: False)
    calls = []

    async def no_connect(self):
        calls.append(1)
        raise AssertionError("connected")
    monkeypatch.setattr(IbkrClient, "_started", no_connect)
    before = snapshot(w)
    code, body = _cbf(w, *extra, pin=True)
    assert code == 1 and "refused" in body["error"] and "connected" not in body["error"], body
    assert calls == [] and changed(before, snapshot(w)) == []
    _no_sends(w, s2)


@pytest.mark.parametrize("extra", [{"state": "stopped"}, {"pin": "test-oca"}])
def test_s8_an_earlier_stopped_or_pinned_clear_is_never_retried_without_evidence(tmp_path, monkeypatch, s2, extra):
    """Lead M8 on 32c3f93: a pending audit record that stopped, or carried an OCA pin, with no
    legacy-evidence fields, on a D without evidence: refused offline by its own rule (not S6),
    nothing changed, no connection."""
    from stock_agent.ibkr.client import IbkrClient
    from tests.test_ibkr_detached_stop_store import _pending
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _pending(w, **extra)
    calls = []

    async def no_connect(self):
        calls.append(1)
        raise AssertionError("connected")
    monkeypatch.setattr(IbkrClient, "_started", no_connect)
    before = snapshot(w)
    code, body = _cbf(w, pin=True)
    assert code == 1, body
    assert "an earlier clear stopped after its audit record or with an OCA pin" in body["error"], body
    assert "STOP" in body["error"] and "connected" not in body["error"]
    assert calls == [] and changed(before, snapshot(w)) == []
    _no_sends(w, s2)


# --- S9 ------------------------------------------------------------------------------------


class _Store:
    def __init__(self, oid_rows=(), perm_rows=()):
        self.oid_rows, self.perm_rows = oid_rows, perm_rows

    def refs_with_order_id(self, client_id, order_id):
        return sorted(r for c, o, r in self.oid_rows if c == client_id and o == order_id)

    def refs_with_perm(self, perm):
        return sorted(r for p, r in self.perm_rows if p == perm)


def _learn(*, rec_oid=0, g_stop=0, po=700, ps=700, transmit=True, parent_perm=0, fill_perm=0, perm_rows=()):
    from stock_agent.ibkr.client import IbkrClient
    order = SimpleNamespace(orderId=2, account="MOCKACCT", action="SELL", orderType="STP", totalQuantity=1,
                            auxPrice=40.0, permId=po, parentPermId=0)
    trade = SimpleNamespace(order=order, orderStatus=SimpleNamespace(permId=ps), contract=SimpleNamespace(conId=9))
    rec = SimpleNamespace(order_id=rec_oid, client_id=7, client_order_id="sa-b-1-sl")
    g = {"stop_id": g_stop, "parent_id": 1, "con_id": 9, "qty": Decimal(1), "stop_price": Decimal("40.0"),
         "parent_perm": parent_perm, "stop_transmit": transmit, "parent_fill": {"perm": fill_perm}}
    me = SimpleNamespace(account="MOCKACCT", orders=_Store(perm_rows=perm_rows))
    return IbkrClient._stop_learn_gap(me, trade, rec, g)


@pytest.mark.parametrize("kw, want", [
    ({}, None),
    ({"transmit": None}, "its send record does not prove the stop was transmitted"),
    ({"transmit": False}, "its send record does not prove the stop was transmitted"),
    ({"rec_oid": 2, "g_stop": 2, "transmit": None}, None),          # ids recorded: the send record is not needed
    ({"po": 0}, "its permanent ids conflict"),
    ({"ps": 0}, "its permanent ids conflict"),
    ({"po": 700, "ps": 701}, "its permanent ids conflict"),
    ({"parent_perm": 700}, "its permanent id is the parent's"),
    ({"fill_perm": 700}, "its permanent id is the parent's"),
    ({"perm_rows": ((700, "sa-b-1-sl"),)}, None),
    ({"perm_rows": ((700, "sa-b-9"),)}, "its permanent id belongs to another order"),
    ({"perm_rows": ((700, "sa-b-1-sl"), (700, "sa-b-9"))}, "its permanent id belongs to another order"),
])
def test_s9_the_learn_guard_binds_the_perms_and_the_send_record(kw, want):
    assert _learn(**kw) == want


def test_s9_a_zero_id_learn_is_bookkeeping_only():
    """The learn writes the ids only; no anchor key, and the stop is marked so no linked
    anchor or automatic pin can follow from it (S3)."""
    from stock_agent.ibkr.client import IbkrClient
    writes, states = [], []
    g = {"ref": "sa-b-1", "symbol": "SPYX", "stop_id": 0, "parent_id": 1, "con_id": 9, "qty": Decimal(1),
         "stop_price": Decimal("40.0"), "parent_perm": 0, "stop_transmit": True, "parent_fill": {"perm": 0}}
    rec = SimpleNamespace(order_id=0, perm_id=0, client_id=7, client_order_id="sa-b-1-sl")
    orders = SimpleNamespace(lookup=lambda ref: rec, bracket_groups=lambda open_only=False: [g],
                             record_ids=lambda ref, **kw: writes.append((ref, kw)),
                             refs_with_order_id=lambda c, o: [], refs_with_perm=lambda p: [],
                             put_state_once=lambda *a, **k: states.append(a))
    me = SimpleNamespace(account="MOCKACCT", orders=orders, settings=SimpleNamespace(client_id=7),
                         _perm_written={}, _zero_id_learned=set())
    me._stop_learn_gap = lambda t, r, gg: IbkrClient._stop_learn_gap(me, t, r, gg)
    order = SimpleNamespace(orderId=2, orderRef="sa-b-1-sl", clientId=7, parentId=1, account="MOCKACCT",
                            action="SELL", orderType="STP", totalQuantity=1, auxPrice=40.0, permId=700, parentPermId=0)
    IbkrClient._learn_perm(me, SimpleNamespace(order=order, orderStatus=SimpleNamespace(permId=700),
                                               contract=SimpleNamespace(conId=9)))
    assert writes == [("sa-b-1-sl", {"order_id": 2, "perm_id": 700})] and states == []
    assert me._zero_id_learned == {"sa-b-1-sl"}


# --- S10 -----------------------------------------------------------------------------------


def test_s10_insert_only_keys_are_never_updated(tmp_path):
    from datetime import datetime, timezone

    from stock_agent.ibkr.client import EXEC_CONFLICT_KEY, PERM_PROV_KEY
    from stock_agent.ibkr.orders_store import INSERT_ONLY_PREFIXES, SqliteOrderStore
    assert {PERM_PROV_KEY, EXEC_CONFLICT_KEY} <= set(INSERT_ONLY_PREFIXES)
    st = SqliteOrderStore(tmp_path / "o.db")
    at = datetime(2026, 12, 31, tzinfo=timezone.utc)
    try:
        for key in (PERM_PROV_KEY + "sa-b-1-sl", EXEC_CONFLICT_KEY + "id:0001.01"):
            assert st.put_state_once(key, "first", at=at) == "first"
            with pytest.raises(ValueError):
                st.put_state(key, "second", at=at)
            with pytest.raises(ValueError):
                st.put_states({"other": "x", key: "second"}, at=at)
            assert st.put_state_once(key, "second", at=at) == "first" and st.get_state(key) == "first"
        assert st.get_state("other") is None                       # the refused batch wrote nothing
        st.put_state("other", "ok", at=at)
        assert st.get_state("other") == "ok"
    finally:
        st.close()


def _evfile(tmp_path, name="ev.json", mode=0o600, size=10):
    p = tmp_path / name
    p.write_bytes(b"{" + b" " * max(size - 2, 0) + b"}")
    os.chmod(p, mode)
    return p


def test_s10_the_evidence_reader_accepts_only_a_small_private_regular_file(tmp_path):
    ok = _evfile(tmp_path)
    assert op._evidence_bytes(str(ok)) == ok.read_bytes()
    link = tmp_path / "link.json"
    link.symlink_to(ok)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    d = tmp_path / "dir"
    d.mkdir(mode=0o700)
    bad = [link, _evfile(tmp_path, "g.json", 0o644), _evfile(tmp_path, "h.json", 0o640), fifo, d,
           _evfile(tmp_path, "big.json", 0o600, op.EVIDENCE_MAX + 1)]
    for p in bad:
        with pytest.raises(ValueError) as e:
            op._evidence_bytes(str(p))
        assert str(tmp_path) not in str(e.value), p
    assert op._evidence_bytes(None) is None
