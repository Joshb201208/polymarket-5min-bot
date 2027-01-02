"""Stage 2 item 5: reconnect / restart recovery (Risk blocker 4; lead rulings C1-C6).

Real on-disk interlock records and orders DBs, real processes for owner liveness. Nothing
here talks to a broker: the mini fake stands in for IB Gateway."""

from __future__ import annotations

import subprocess
import sys

import pytest

from stock_agent.ibkr import write_interlock as wil


# ------------------------------------------------------------------ owner binding (C1)

def _dead_owner() -> dict:
    """The binding of a real process that has since exited (pid gone)."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        own = wil.owner_id(p.pid)
    finally:
        p.kill()
        p.wait()
    assert own is not None and own["pid"] == p.pid
    return own


def _running(path, owner, **extra):
    """A RUNNING record as a previous process wrote it (its own binding)."""
    rec = wil.write_state(path, wil.RUNNING, epoch_id="e-test", **extra)
    body = dict(rec, owner=owner, pid=owner["pid"])
    path.write_text(__import__("json").dumps(body, sort_keys=True))
    got, why = wil.read_record(path)
    assert why is None
    return got


def test_running_records_bind_boot_id_pid_and_start_time(tmp_path):
    p = tmp_path / "x.write-interlock"
    rec = wil.write_state(p, wil.RUNNING, epoch_id="e-test")
    assert rec["owner"] == wil.owner_id() and rec["owner"]["pid"] == rec["pid"]
    assert "owner" not in wil.write_state(p, wil.HELD, why="t")         # only RUNNING carries it
    assert not wil.owner_dead(rec)                                      # this live process


def test_a_dead_owner_is_dead_and_a_live_one_or_an_unbound_one_is_not(tmp_path):
    p = tmp_path / "x.write-interlock"
    assert wil.owner_dead(_running(p, _dead_owner()))
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        own = wil.owner_id(live.pid)
        assert not wil.owner_dead(_running(p, own))                     # alive: never taken over
        # the same pid with another start time: the bound process is gone (pid reuse)
        assert wil.owner_dead(_running(p, dict(own, start=own["start"] - 1)))
    finally:
        live.kill()
        live.wait()
    me = wil.owner_id()
    assert wil.owner_dead(_running(p, dict(me, boot_id="00000000-0000-0000-0000-000000000000")))  # rebooted
    rec = _running(p, me)
    for bad in ({}, {"boot_id": ""}, {"pid": "x"}, None):
        body = dict(rec, owner=dict(me, **bad) if bad is not None else None)
        assert not wil.owner_dead(body)
    assert not wil.owner_dead(dict(rec, owner=dict(_dead_owner(), pid=0)))   # no real pid


# ------------------------------------------------------------------ takeover helper (C2, C6)

def test_takeover_rewrites_only_a_dead_owners_plain_running_record_of_the_same_epoch(tmp_path):
    p = tmp_path / "x.write-interlock"
    basis = _running(p, _dead_owner(), binding={"data_dir": "d"})
    new = wil.takeover_running(p, basis, epoch_id="e-test", audit={"generation": 3})
    back, _ = wil.read_record(p)
    assert back == new and new["state"] == wil.RUNNING and new["nonce"] != basis["nonce"]
    assert new["owner"] == wil.owner_id() and new["epoch_id"] == "e-test" and new["binding"] == {"data_dir": "d"}
    assert new["takeover"] == {"generation": 3, "from_nonce": basis["nonce"], "from_pid": basis["pid"]}


@pytest.mark.parametrize("case", ["alive", "epoch", "changed", "held", "post_probe", "all_writes",
                                  "proof_started", "unbound"])
def test_takeover_refuses_everything_else_and_leaves_the_bytes(tmp_path, case):
    p = tmp_path / "x.write-interlock"
    owner = wil.owner_id() if case == "alive" else _dead_owner()
    extra = {"post_probe": True} if case == "post_probe" else {"all_writes": True} if case == "all_writes" else \
        {"proof_started": "2026-12-28T00:00:00+00:00"} if case == "proof_started" else {}
    basis = _running(p, owner, **extra)
    if case == "held":
        basis = wil.write_state(p, wil.HELD, epoch_id="e-test", why="t")
    if case == "unbound":
        body = {k: v for k, v in basis.items() if k != "owner"}
        p.write_text(__import__("json").dumps(body, sort_keys=True))
        basis = wil.read_record(p)[0]
    if case == "changed":
        stale = dict(basis)
        basis = _running(p, owner)                       # another record now
        basis, stale = stale, basis
    before = p.read_bytes()
    with pytest.raises(RuntimeError):
        wil.takeover_running(p, basis, epoch_id="other" if case == "epoch" else "e-test", audit={})
    assert p.read_bytes() == before


# ------------------------------------------------------------------ the pure reconcile (gate)

from datetime import datetime, timezone  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from stock_agent.ibkr import reconcile_gate as rg  # noqa: E402
from tests.ibkr_mini_fake import Execution, Fill, OrderStatus, Position, Trade  # noqa: E402

ACCT = "U0000001"
CID = 17


def _group(ref="sa-b1", sym="SPYX", con=1340, qty=10, **kw):
    base = dict(ref=ref, symbol=sym, con_id=con, qty=qty, parent_id=11, tp_id=0, stop_id=13, parent_perm=0,
                tp_perm=0, stop_perm=0, stop_price=45.0, tp_price=0.0,
                created_at=datetime(2026, 12, 28, 15, tzinfo=timezone.utc))
    base.update(kw)
    return SimpleNamespace(**base)


def _trade(ref, oid, *, action="SELL", typ="STP", qty=10, status="Submitted", client=CID, con=1340, perm=0):
    from stock_agent.ibkr.ib_types import Contract, Order
    o = Order(orderId=oid, clientId=client, permId=perm or 5000 + oid, action=action, totalQuantity=qty,
              orderType=typ, tif="GTC", orderRef=ref, account=ACCT)
    return Trade(Contract(secType="STK", symbol="SPYX", conId=con), o,
                 OrderStatus(oid, status, 0, qty, 0, o.permId, client))


def _legs2(g, parent_status="Submitted"):
    """The single-stop bracket (lead ruling after Risk's HOLD on d940dcef): parent + stop."""
    return [_trade(g.ref, g.parent_id, action="BUY", typ="LMT", status=parent_status),
            _trade(g.ref + "-sl", g.stop_id, status="PreSubmitted")]


def _fill(ref, qty, *, client=CID, perm=5011):
    from stock_agent.ibkr.ib_types import Contract
    return Fill(Contract(secType="STK", symbol="SPYX", conId=1340),
                Execution(execId=f"0001.{ref}", acctNumber=ACCT, side="BOT", shares=qty, price=50.0, permId=perm,
                          clientId=client, orderId=11, orderRef=ref))


def _eval(groups, opens, *, completed=None, execs=None, positions=None, prot="PROTECTED", own_refs=None):
    known = own_refs if own_refs is not None else {r for g in groups for r in (g.ref, g.ref + "-sl")}
    calls = []

    def protection(g, trades, own_qty, *, require_oca_echo):
        calls.append((g.ref, own_qty, require_oca_echo))
        return (prot(g) if callable(prot) else prot), "test"
    snap = rg.Snapshot(5, ACCT, opens, [] if completed is None else completed, [] if execs is None else execs,
                       [] if positions is None else positions)
    v = rg.evaluate(snap, groups=groups, own=lambda r, c, p: r in known and c == CID, protection=protection,
                    require_oca_echo=True, client_id=CID)
    return v, calls


def test_gate_both_legs_echoed_and_protected_agrees():
    g = _group()
    v, calls = _eval([g], _legs2(g), positions=[Position(ACCT, SimpleNamespace(conId=1340), 10, 50.0)])
    assert v.ok and not v.unknown and v.reasons == [] and v.symbol_blocks == {}
    from decimal import Decimal
    assert calls == [("sa-b1", Decimal(10), True)]


def test_gate_a_flat_account_with_no_groups_agrees():
    v, _ = _eval([], [])
    assert v.ok and v.counts["groups"] == 0


@pytest.mark.parametrize("missing", ["open_trades", "completed_trades", "executions", "positions"])
def test_gate_a_read_that_did_not_answer_is_unknown_never_ok(missing):
    snap = rg.Snapshot(5, ACCT, [], [], [], [])
    setattr(snap, missing, None)
    v = rg.evaluate(snap, groups=[], own=lambda *a: True, protection=lambda *a, **k: ("PROTECTED", ""),
                    require_oca_echo=True, client_id=CID)
    assert not v.ok and v.unknown


def test_gate_an_unreadable_envelope_is_unknown():
    v = rg.evaluate(rg.Snapshot(5, ACCT, [], [], [], []), groups=[], own=lambda *a: True,
                    protection=lambda *a, **k: ("PROTECTED", ""), require_oca_echo=None, client_id=CID)
    assert not v.ok and v.unknown


@pytest.mark.parametrize("state,unknown", [("UNPROTECTED", False), ("UNKNOWN", True)])
def test_gate_a_bad_protection_holds(state, unknown):
    g = _group()
    v, _ = _eval([g], _legs2(g), positions=[Position(ACCT, SimpleNamespace(conId=1340), 10, 50.0)], prot=state)
    assert not v.ok and v.unknown is unknown


@pytest.mark.parametrize("state", ["PENDING", "CLOSED"])
def test_gate_pending_and_closed_agree(state):
    g = _group()
    v, _ = _eval([g], _legs2(g), prot=state)
    assert v.ok


def test_gate_a_missing_stop_is_a_global_hold():
    g = _group()
    v, calls = _eval([g], _legs2(g)[:1])
    assert not v.ok and "partly echoed" in " ".join(v.reasons) and calls == [] and v.symbol_blocks == {}


@pytest.mark.parametrize("state,ok", [("PROTECTED", True), ("UNKNOWN", False), ("UNPROTECTED", False)])
def test_gate_a_missing_parent_with_the_stop_is_protections_call(state, ok):
    """Lead heads-up (next session): the filled parent aged out of IBKR's reads; both
    stop echoed: bracket.protection decides (item 2's next-session rules)."""
    g = _group()
    v, calls = _eval([g], _legs2(g)[1:], prot=state)
    assert v.ok is ok and [c[0] for c in calls] == [g.ref]
    assert "partly echoed" not in " ".join(v.reasons)
    assert v.unknown is (state == "UNKNOWN")


def test_gate_no_evidence_at_all_blocks_only_that_symbol_c3():
    g, h = _group(), _group(ref="sa-b2", sym="QQQX", con=1500, parent_id=21, tp_id=0, stop_id=23)
    v, calls = _eval([g, h], _legs2(h), positions=[Position(ACCT, SimpleNamespace(conId=1500), 10, 50.0)])
    assert v.ok and v.symbol_blocks == {"SPYX": "2026-12-28"} and [c[0] for c in calls] == ["sa-b2"]


def test_gate_no_evidence_but_a_position_on_that_contract_holds():
    g = _group()
    v, _ = _eval([g], [], positions=[Position(ACCT, SimpleNamespace(conId=1340), 10, 50.0)])
    assert not v.ok and v.symbol_blocks == {"SPYX": "2026-12-28"}


def test_gate_a_fill_after_the_write_counts_as_evidence():
    g = _group()
    v, _ = _eval([g], _legs2(g)[1:], execs=[_fill(g.ref, 10)],
                 positions=[Position(ACCT, SimpleNamespace(conId=1340), 10, 50.0)])
    assert v.ok


@pytest.mark.parametrize("case", ["foreign_order", "own_order_no_group", "foreign_fill", "untracked_position",
                                  "short", "two_groups_one_contract"])
def test_gate_anything_untracked_holds(case):
    g = _group()
    opens, execs, pos, groups, own = _legs2(g), [], [Position(ACCT, SimpleNamespace(conId=1340), 10, 50.0)], [g], None
    if case == "foreign_order":
        opens.append(_trade("", 0, client=0))
    elif case == "own_order_no_group":
        opens.append(_trade("sa-other", 40))
        own = {"sa-b1", "sa-b1-sl", "sa-other"}
    elif case == "foreign_fill":
        execs.append(_fill("", 5, client=0, perm=4242))
    elif case == "untracked_position":
        pos.append(Position(ACCT, SimpleNamespace(conId=999), 3, 10.0))
    elif case == "short":
        pos = [Position(ACCT, SimpleNamespace(conId=1340), -10, 50.0)]
    else:
        h = _group(ref="sa-b2", parent_id=21, tp_id=0, stop_id=23)
        groups.append(h)
        opens += _legs2(h)
    v, _ = _eval(groups, opens, execs=execs, positions=pos, own_refs=own)
    assert not v.ok and not v.unknown and v.reasons


def test_gate_other_accounts_rows_are_ignored():
    v, _ = _eval([], [], positions=[Position("U0000002", SimpleNamespace(conId=999), 3, 10.0)])
    assert v.ok


# ------------------------------------------------------------------ the gate's state (real orders DB)

def _gate(tmp_path, now=datetime(2026, 12, 28, 15, tzinfo=timezone.utc)):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    store = SqliteOrderStore(tmp_path / "o.sqlite3")
    said = []
    clock = {"now": now}
    return rg.ReconcileGate(store, now=lambda: clock["now"], say=lambda *a: said.append(a)), store, said, clock


def test_gate_state_boot_frozen_then_lifts_only_for_its_own_generation(tmp_path):
    gate, store, said, _ = _gate(tmp_path)
    assert gate.freeze_reason(1, True) == rg.FROZEN_BOOT and gate.unknown_reason(1, True)
    assert gate.apply(rg.Verdict(ok=True), 1, lambda: 1)
    assert gate.freeze_reason(1, True) is None and gate.unknown_reason(1, True) is None
    assert gate.freeze_reason(1, False) and gate.freeze_reason(2, True)       # unreconciled / another gen
    gate.on_bump()
    assert gate.freeze_reason(1, True) == rg.FROZEN_BUMP and gate.unknown_reason(1, True)
    assert said == []                                                        # a clean lift pages nothing
    store.close()


def test_gate_state_a_generation_change_during_the_read_never_lifts(tmp_path):
    gate, store, said, _ = _gate(tmp_path)
    assert not gate.apply(rg.Verdict(ok=True), 1, lambda: 2)
    assert gate.freeze_reason(1, True) and gate.freeze_reason(2, True) and said == []
    store.close()


def test_gate_state_a_mismatch_is_durable_until_an_operator_clears_it(tmp_path):
    gate, store, said, _ = _gate(tmp_path)
    assert not gate.apply(rg.Verdict(ok=False, reasons=["x mismatch"]), 1, lambda: 1)
    assert "x mismatch" in gate.freeze_reason(1, True) and gate.unknown_reason(1, True) is None  # exits go
    assert [s[3] for s in said] == [rg.PAGE_NAME]
    gate2 = rg.ReconcileGate(store, now=gate.now, say=lambda *a: None)       # a restart reads it back
    assert not gate2.apply(rg.Verdict(ok=True), 2, lambda: 2)
    assert "x mismatch" in gate2.freeze_reason(2, True)
    assert gate2.clear_hold(by="operator") and not gate2.clear_hold(by="operator")
    assert gate2.apply(rg.Verdict(ok=True), 3, lambda: 3) and gate2.freeze_reason(3, True) is None
    store.close()


def test_gate_state_unknown_freezes_exits_too_and_is_not_latched(tmp_path):
    gate, store, said, _ = _gate(tmp_path)
    assert not gate.apply(rg.Verdict(ok=False, unknown=True, reasons=["IBKR order state unknown: t"]), 1, lambda: 1)
    assert gate.unknown_reason(1, True) == "IBKR order state unknown: t" and gate.freeze_reason(1, True)
    assert gate.durable_hold() is None
    assert gate.apply(rg.Verdict(ok=True), 2, lambda: 2) and gate.freeze_reason(2, True) is None
    store.close()


def test_gate_state_symbol_block_lasts_the_new_york_day_and_survives_a_restart(tmp_path):
    gate, store, said, clock = _gate(tmp_path)
    assert gate.apply(rg.Verdict(ok=True, symbol_blocks={"SPYX": "2026-12-28"}), 1, lambda: 1)
    assert gate.freeze_reason(1, True) is None and gate.symbol_block("SPYX") and gate.symbol_block("QQQX") is None
    assert [s[3] for s in said] == [rg.PAGE_NAME + "-symbol"]
    again = rg.ReconcileGate(store, now=lambda: clock["now"], say=lambda *a: None)
    clock["now"] = datetime(2026, 12, 29, 4, 59, tzinfo=timezone.utc)      # 23:59 New York
    assert again.symbol_block("SPYX")
    clock["now"] = datetime(2026, 12, 29, 5, 0, tzinfo=timezone.utc)       # the next New York day
    assert again.symbol_block("SPYX") is None
    store.close()


def test_gate_state_an_unreadable_hold_or_block_record_holds(tmp_path):
    gate, store, _, _ = _gate(tmp_path)
    store.put_state(rg.HOLD_ROW, "{not json", at=gate.now())
    store.put_state(rg.SYMBOL_BLOCKS_ROW, "[1]", at=gate.now())
    assert gate.apply(rg.Verdict(ok=True), 1, lambda: 1) is False
    assert "unreadable" in gate.freeze_reason(1, True) and gate.symbol_block("ANY")
    store.close()


# ------------------------------------------------------------------ restart takeover, end to end

import asyncio  # noqa: E402
import dataclasses  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402

from stock_agent.ibkr import client as cl  # noqa: E402
from stock_agent.ibkr.orders_store import SqliteOrderStore  # noqa: E402
from tests.test_ibkr_bootstrap_interlock import DB, _epoch, _phase_marker, dress  # noqa: E402,F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker, a_minute_later, make, run  # noqa: E402,F401




async def _start(data, *, stage=2, tweak=None):
    """One bot process start on ``data`` at config stage ``stage`` (Gateway phase marker)."""
    from datetime import datetime as _dt, timezone as _tz
    _phase_marker(data)
    ib, c = make()
    ib.now = _dt.now(_tz.utc)
    c.clock = lambda: ib.now
    ib.positions = []
    if tweak:
        tweak(ib)
    c.settings = c.session.settings = dataclasses.replace(c.settings, entry_stage=stage)
    c.orders = SqliteOrderStore(data / DB)
    said: list = []
    c.session.alert = lambda level, title, body, key: said.append((level, title, body, key))
    ok = await c.connect()
    return ib, c, said, ok


def _crashed_first_start(tmp_path, dress, monkeypatch, owner):
    """Epoch, dress clear, first start armed RUNNING (bound to ``owner``), then the process
    dies without closing (no clean stop, no CLEAN record)."""
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    monkeypatch.setattr(wil, "owner_id", lambda pid=None, _o=owner: dict(_o))

    async def first():
        ib, c, _said, ok = await _start(data)
        assert ok and c._interlock_armed and c.stage2_enabled(), (ok, c._interlock_hold, c.session.status_reason, c.stage2_enabled())
        c.session._closed = True               # the process dies: no aclose, no CLEAN
        if c.session._supervisor is not None:
            c.session._supervisor.cancel()
        c.orders.close()
    run(first())
    return data


def _real_owner(monkeypatch):
    monkeypatch.setattr(wil, "owner_id", _REAL_OWNER_ID)


_REAL_OWNER_ID = wil.owner_id


def test_restart_takes_over_a_dead_owners_running_record_after_a_clean_reconcile(tmp_path, dress, monkeypatch):
    data = _crashed_first_start(tmp_path, dress, monkeypatch, _dead_owner())
    p = data / (DB + ".write-interlock")
    old = wil.read_record(p)[0]
    assert old["state"] == wil.RUNNING and wil.owner_dead(old)
    _real_owner(monkeypatch)

    async def second():
        ib, c, said, ok = await _start(data)
        try:
            assert ok and c._interlock_armed and c._interlock_hold is None
            new = wil.read_record(p)[0]
            assert new["state"] == wil.RUNNING and new["nonce"] == c._interlock_nonce != old["nonce"]
            assert new["owner"] == wil.owner_id() and new["epoch_id"] == old["epoch_id"]
            assert new["takeover"]["from_nonce"] == old["nonce"]
            assert c.reconcile_freeze_reason() is None and c.order_state_unknown_reason() is None
            day = c.now().astimezone(cl._NY).date().isoformat()
            assert json.loads(c.orders.get_state(cl.TAKEOVER_COUNT_ROW)) == {day: 1}
            log = json.loads(c.orders.get_state(cl.TAKEOVER_LOG_PREFIX + new["nonce"]))
            assert log["old_nonce"] == old["nonce"] and log["new_nonce"] == new["nonce"] and "counts" in log
            assert [k for *_x, k in said if k == "ibkr:stage2-takeover"] == ["ibkr:stage2-takeover"]     # C5 even clean
            assert ib.placed == [] and ib.cancelled == []
            st = rg.read_status(data / DB)                               # the observer's row names the new owner
            assert st["status"]["nonce"] == new["nonce"] and st["status"]["writer"] == new["owner"]
            assert st["status"]["freeze_class"] == "none"
            assert "takeover" in [e["event"] for e in st["events"]["events"]]
        finally:
            await c.aclose()
            c.orders.close()
    run(second())


@pytest.mark.parametrize("case", ["alive", "limit", "stage1", "mismatch", "epoch"])
def test_restart_never_takes_over_otherwise_and_leaves_the_record(tmp_path, dress, monkeypatch, case):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import stock
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        owner = wil.owner_id(live.pid) if case == "alive" else _dead_owner()
        data = _crashed_first_start(tmp_path, dress, monkeypatch, owner)
        p = data / (DB + ".write-interlock")
        _real_owner(monkeypatch)
        if case == "limit" or case == "epoch":
            st = SqliteOrderStore(data / DB)
            from datetime import datetime as _dt, timezone as _tz
            if case == "limit":
                day = _dt.now(_tz.utc).astimezone(cl._NY).date().isoformat()
                st.put_state(cl.TAKEOVER_COUNT_ROW, json.dumps({day: 3}), at=_dt.now(_tz.utc))
            else:
                st.put_state(wil.EPOCH_KEY, "another-epoch", at=_dt.now(_tz.utc))
            st.close()
        before = p.read_bytes()
        tweak = (lambda ib: ib.positions.append(Position("U0000001", stock("SPYX"), 3, 40.0))) \
            if case == "mismatch" else None

        async def second():
            ib, c, said, ok = await _start(data, stage=3 if case == "stage1" else 2, tweak=tweak)
            try:
                assert not c._interlock_armed and c._interlock_hold
                assert p.read_bytes() == before                     # never rewritten
                assert not any(k == "ibkr:stage2-takeover" for *_x, k in said)
                assert ib.placed == [] and ib.cancelled == []
                if case == "mismatch":
                    assert "untracked holding" in c.reconcile_freeze_reason()
            finally:
                await c.aclose()
                c.orders.close()
        run(second())
    finally:
        live.kill()
        live.wait()


# ------------------------------------------------------------------ submission boundaries (real store records)

from stock_agent.broker import BrokerError  # noqa: E402
from stock_agent.ibkr.ib_types import Position as _Pos  # noqa: E402
from tests.test_ibkr_equity import LIVE, stock  # noqa: E402
from tests.test_ibkr_stage2_bracket import _s2_client as _bracket_client, _send, s2  # noqa: E402,F401

_ACCESSORS = ("reconcile_freeze_reason", "order_state_unknown_reason", "reconcile_symbol_block")


async def _s2_client(tmp_path, monkeypatch):
    """The equity engineer's Stage 2 client with item 5's REAL accessors (his helper stubs
    them clear; the instance stubs are removed so the class methods answer)."""
    ib, c = await _bracket_client(tmp_path, monkeypatch, ok=True)
    for name in _ACCESSORS:
        vars(c).pop(name)
    return ib, c


def _db(tmp_path):
    return tmp_path / "data-ibkr-stage2-2027-01-04" / "orders.sqlite3"     # his helper's epoch


class Crash(BaseException):
    """The process dies here: nothing after this point runs (not even except-Exception)."""


def _die(c):
    """The bot process dies: its session stops, nothing is closed or cleaned."""
    c.session._closed = True
    if c.session._supervisor is not None:
        c.session._supervisor.cancel()


async def _restart(ib, tmp_path):
    """A new bot process on the same orders DB, connected to the same broker state (the
    Gateway kept the transmitted orders, executions and positions; untransmitted legs
    were never at IBKR)."""
    _die_ib = ib
    ib2, c2 = make()
    c2.orders = SqliteOrderStore(_db(tmp_path))
    c2.settings = c2.session.settings = dataclasses.replace(c2.settings, expected_regime="margin_no_borrow", entry_stage=2)
    ib2._trades = [t for t in _die_ib._trades if id(t) not in _die_ib._held]
    ib2.positions, ib2.executions = list(_die_ib.positions), list(_die_ib.executions)
    # the same Gateway keeps its own copies (the broker-assigned OCA echo the first process pinned)
    ib2._wire = dict(_die_ib._wire)
    ib2.bracket_oca_group, ib2.bracket_oca_type = _die_ib.bracket_oca_group, _die_ib.bracket_oca_type
    ib2.next_perm, ib2.next_id = _die_ib.next_perm + 100, _die_ib.next_id + 100
    ib2.status_on_listing = _die_ib.status_on_listing     # the same Gateway: status after each open row
    said: list = []
    c2.session.alert = lambda level, title, body, key: said.append(key)
    assert await c2.connect(), (c2.session.status_reason, c2.session.write_reason)
    return ib2, c2, said


def _crash_at(c, ib, where, monkeypatch):
    """Arm the crash point. ``where``: before_intent | fence_only | intent_no_write |
    held_legs_no_echo | all_written_no_echo."""
    if where == "before_intent":
        monkeypatch.setattr(c.orders, "fence_debit", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    elif where == "fence_only":
        monkeypatch.setattr(c.orders, "record_bracket_send", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    else:
        real, n = ib.placeOrder, {"calls": 0}
        die_before = {"intent_no_write": 1, "held_legs_no_echo": 2, "all_written_no_echo": 99}[where]

        def place(contract, order):
            n["calls"] += 1
            if n["calls"] == die_before:
                raise Crash()
            t = real(contract, order)
            if where == "all_written_no_echo" and n["calls"] == 2:
                raise Crash()              # both legs at IBKR, the process died before the echo
            return t
        monkeypatch.setattr(ib, "placeOrder", place)
        monkeypatch.setattr(ib, "cancelOrder", lambda *a, **k: (_ for _ in ()).throw(Crash()))


@pytest.mark.parametrize("where,blocked", [("before_intent", False), ("fence_only", True),
                                           ("intent_no_write", True), ("held_legs_no_echo", True),
                                           ("all_written_no_echo", False)])
def test_a_crash_at_each_submission_boundary_resumes_or_blocks_and_never_resends(tmp_path, monkeypatch, s2,
                                                                                 where, blocked):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        assert c.reconcile_freeze_reason() is None          # the real gate, reconciled on connect
        _crash_at(c, ib, where, monkeypatch)
        with pytest.raises(Crash):
            await _send(c)
        _die(c)
        at_broker = len([t for t in ib._trades if id(t) not in ib._held])
        ib2, c2, said = await _restart(ib, tmp_path)
        try:
            assert c2.reconcile_freeze_reason() is None and c2.order_state_unknown_reason() is None
            assert c2.reconcile_symbol_block("QQQX") is None     # other symbols resume
            groups = c2.orders.bracket_groups(open_only=True)
            if blocked:
                # C3: no broker evidence: never re-sent, reservation (the fence / group row) kept,
                # the symbol waits for the next New York day
                assert "no broker evidence" in (c2.reconcile_symbol_block("SPYX", 1340) or "")
                assert "ibkr:stage2-reconcile-symbol" in said
                with pytest.raises(BrokerError):
                    await _send(c2)
                with pytest.raises(BrokerError):
                    await _send(c2, ref="sa-b-2")
                assert at_broker == 0
            else:
                assert c2.reconcile_symbol_block("SPYX", 1340) is None
            if where in ("intent_no_write", "held_legs_no_echo", "all_written_no_echo"):
                assert [g["ref"] for g in groups] == ["sa-b-1"]          # the group row stays
            else:
                assert groups == []
            if where == "all_written_no_echo":
                assert at_broker == 2                                    # PENDING at IBKR: resumes
            assert ib2.placed == [] and ib2.cancelled == []             # nothing re-sent or cancelled
        finally:
            await c2.aclose()
    run(go())


async def _sent_and_filled(tmp_path, monkeypatch, *, stop_status=None, drop_leg=None):
    ib, c = await _s2_client(tmp_path, monkeypatch)
    await _send(c)
    parent = next(t for t in ib._trades if t.order.orderRef == "sa-b-1")
    if drop_leg is None:
        ib.fill(parent, 1, 50.0, "0000e1.01")
        ib.positions = [_Pos(LIVE, stock("SPYX", 1340), 1.0, 50.0)]
        ib.orderStatusEvent.emit(parent)           # the real wrapper's received Filled status
    stop = next(t for t in ib._trades if t.order.orderRef == "sa-b-1-sl")
    if stop_status:
        ib.status(stop, stop_status)
    if drop_leg:
        ib._trades = [t for t in ib._trades if t.order.orderRef != "sa-b-1" + drop_leg]
    return ib, c


def test_a_crash_after_the_fill_before_reconcile_resumes_when_the_stop_covers_it(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        _die(c)
        ib2, c2, said = await _restart(ib, tmp_path)
        try:
            assert c2.reconcile_freeze_reason() is None and c2.reconcile_symbol_block("SPYX", 1340) is None
            assert "ibkr:stage2-reconcile" not in said
            assert ib2.placed == [] and ib2.cancelled == []
        finally:
            await c2.aclose()
    run(go())


@pytest.mark.parametrize("case", ["stop_cancelled", "stop_missing"])
def test_an_unprotected_or_partly_echoed_bracket_after_restart_freezes_alerts_and_touches_nothing(
        tmp_path, monkeypatch, s2, case):
    async def go():
        if case == "stop_cancelled":
            ib, c = await _sent_and_filled(tmp_path, monkeypatch, stop_status="Cancelled")
        else:
            ib, c = await _sent_and_filled(tmp_path, monkeypatch, drop_leg="-sl")
        _die(c)
        ib2, c2, said = await _restart(ib, tmp_path)
        try:
            why = c2.reconcile_freeze_reason()
            assert why and ("unprotected" in why if case == "stop_cancelled" else "partly echoed" in why)
            assert "ibkr:stage2-reconcile" in said
            assert c2.order_state_unknown_reason() is None    # a known mismatch: exits may still go
            with pytest.raises(BrokerError):
                await _send(c2, ref="sa-b-2", symbol="QQQX")
            assert ib2.placed == [] and ib2.cancelled == []   # no new stop, nothing cancelled
            st = SqliteOrderStore(_db(tmp_path))
            try:
                assert st.get_state(rg.HOLD_ROW)                # durable: survives the next restart
            finally:
                st.close()
        finally:
            await c2.aclose()
    run(go())


@pytest.mark.parametrize("event", ["socket", "1101", "1100_1102"])
def test_disconnect_daily_restart_and_1101_freeze_at_once_then_lift_after_reconcile(tmp_path, monkeypatch, s2,
                                                                                     event):
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        assert c.reconcile_freeze_reason() is None
        n = len(ib.placed)
        connects = ib.connect_calls
        a_minute_later(ib, c)                       # R13: the reconnect's beat is a newer minute
        if event == "socket":                       # IBKR's daily Gateway restart closes the socket
            ib.disconnect()
        elif event == "1101":                       # on the SDK's errorEvent, as the Gateway sends it
            ib.errorEvent.emit(-1, 1101, "connectivity restored, data lost", None)
        else:
            ib.errorEvent.emit(-1, 1100, "connectivity lost", None)
            assert c.reconcile_freeze_reason()
            ib.errorEvent.emit(-1, 1102, "connectivity restored, data maintained", None)
        assert c.reconcile_freeze_reason()          # frozen immediately, before any read
        with pytest.raises(BrokerError, match="reconcile|resync|generation"):
            await c._stage2_entry_gate("QQQX", 0, 1)  # the equity engineer's entry gate refuses
        await asyncio.sleep(0)                      # 1101/1102: the client closes the socket (R5)
        assert await c.connect()
        assert ib.connect_calls > connects          # every subscription re-made by a NEW connection
        assert c.stream.reason() is None            # its initial batch + heartbeat proven again
        assert c.reconcile_freeze_reason() is None  # the new generation reconciled: lifted
        assert len(ib.placed) == n and ib.cancelled == []
        await c.aclose()
    run(go())


def test_a_foreign_order_seen_after_1101_keeps_the_freeze_and_is_left_alone(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        said: list = []
        c.session.alert = lambda level, title, body, key: said.append(key)
        n = len(ib.placed)
        ib.errorEvent.emit(-1, 1101, "connectivity restored, data lost", None)
        await asyncio.sleep(0)
        ib.add_foreign(symbol="SPYX", action="SELL", qty=10, client_id=0, order_id=0)
        await c.connect()
        assert c.reconcile_freeze_reason() and "ibkr:stage2-reconcile" in said
        assert len(ib.placed) == n and ib.cancelled == []
        await c.aclose()
    run(go())


def test_next_session_parent_aged_out_follows_bracket_protection_and_sends_nothing(tmp_path, monkeypatch, s2):
    """Lead heads-up (next-session restart): the filled parent is absent from every broker
    read, the stop still works. The gate does not call it "partly echoed"; the group's
    state is bracket.protection's (item 2's FILLED/CLOSED/UNKNOWN rules), and nothing is
    sent or cancelled either way."""
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        _die(c)
        ib.executions = []                                       # a new session: no executions
        ib._trades = [t for t in ib._trades if t.order.orderRef != "sa-b-1"]   # parent aged out
        ib2, c2, said = await _restart(ib, tmp_path)
        try:
            row = c2.orders.bracket_groups(open_only=True)[0]
            # the oracle sees the same evidence as the gate (fresh rows and their raw wire copies)
            state, _why = await c2._group_protection(row)
            why = c2.reconcile_freeze_reason() or ""
            assert "partly echoed" not in why
            if state.name in rg.OK_STATES:
                assert why == ""
            elif state.name == "UNKNOWN":
                assert why and c2.order_state_unknown_reason()
            else:
                assert f"protection is {state.name.lower()}" in why
            assert ib2.placed == [] and ib2.cancelled == []
        finally:
            await c2.aclose()
    run(go())


def test_after_1101_entries_stay_frozen_until_the_account_subscription_is_live_again(tmp_path, monkeypatch, s2):
    """Risk on 1101 (data lost, re-subscribe): the client reconnects; until the NEW
    connection's account stream is proven (initial batch to accountDownloadEnd, AccountReady,
    TradingType-S, heartbeat) new entries stay frozen even though the order reads agree."""
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        n = len(ib.placed)
        ib.download_ends = False                    # the re-made account subscription never completes
        ib.errorEvent.emit(-1, 1101, "connectivity restored, data lost", None)
        await asyncio.sleep(0)
        await c.connect()
        why = c.reconcile_freeze_reason()
        assert c.session.reconciled_generation == c.session.connection_generation   # order reads agreed
        assert "account subscription is not live" in (why or "")
        with pytest.raises(BrokerError):
            await c._stage2_entry_gate("QQQX", 0)
        assert c.order_state_unknown_reason() is None or "unknown" in c.order_state_unknown_reason()
        ib.download_ends = True                     # a later reconnect proves it: lifted
        ib.disconnect()
        a_minute_later(ib, c)                       # R13: the reconnect's beat is a newer minute
        assert await c.connect()
        assert c.reconcile_freeze_reason() is None
        assert len(ib.placed) == n and ib.cancelled == []
        await c.aclose()
    run(go())


_SHAPES = {
    "one": [(1777, "QQQX", 3)],
    "several": [(1777, "QQQX", 3), (1888, "IWMX", 250), (1999, "DIAX", 1)],
    "fractional": [(1777, "QQQX", 0.5)],
    "odd_symbol": [(1777, "BRK B<@x>", 12)],
    "no_symbol": [(1777, None, 7)],
}


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_the_untracked_holding_page_and_hold_are_fixed_text_for_any_holdings(tmp_path, shape):
    """Security S3 (overrides lead ruling (1)'s SYMBOL qty wording): the paged reason, the
    durable hold row and the freeze reason are one constant: no symbol, quantity or count."""
    g = _group()
    rows = [Position(ACCT, SimpleNamespace(conId=1340), 10, 50.0)]
    rows += [Position(ACCT, SimpleNamespace(conId=con, **({"symbol": s} if s else {})), q, 99.0)
             for con, s, q in _SHAPES[shape]]
    v, _ = _eval([g], _legs2(g), positions=rows)
    assert not v.ok and v.reasons == [rg.UNTRACKED_HOLDING]
    gate, store, said, _ = _gate(tmp_path)
    assert not gate.apply(v, 1, lambda: 1)
    title_body = [(t, b) for _lvl, t, b, _k in said]
    assert len(title_body) == 1 and rg.UNTRACKED_HOLDING in title_body[0][1]
    texts = [title_body[0][0], title_body[0][1], gate.freeze_reason(1, True), store.get_state(rg.HOLD_ROW)]
    expected_body = ("After the IBKR connection changed, broker orders, executions or positions do not agree "
                     f"with the bot's records ({rg.UNTRACKED_HOLDING}). Nothing is re-sent and no working order "
                     "or stop is cancelled. An operator reconciles at IBKR and clears the reconcile hold.")
    assert title_body[0][1] == expected_body
    for text in texts:
        for _con, s, q in _SHAPES[shape]:
            assert not (s and s.split()[0] in text)
        assert not any(ch.isdigit() for ch in title_body[0][1])          # no quantity, no count
        assert ACCT not in text and "99" not in text
    store.close()


# --- the read-only gate status row a separate observer process reads (lead 2:13) -------------

def test_the_gate_status_row_follows_bump_and_reconcile_and_reads_from_the_real_db_file(tmp_path,
                                                                                       monkeypatch, s2):
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        db = _db(tmp_path)
        assert db.is_file()
        st = rg.read_status(db)
        s, ev = st["status"], st["events"]
        assert s["schema"] == 1 and s["event"] == "reconciled" and s["freeze_class"] == "none"
        assert s["generation"] == s["reconciled_generation"] == c.session.connection_generation
        assert s["connected"] is True and s["upstream_lost"] is False
        assert s["writer"] == wil.owner_id() and s["nonce"] == c._interlock_nonce
        assert s["epoch_id"] == c.orders.get_state(wil.EPOCH_KEY)
        assert ev["last_seq"] == s["seq"] == ev["events"][-1]["seq"]
        gen0 = s["generation"]
        ib.errorEvent.emit(-1, 1101, "connectivity restored, data lost", None)
        s = rg.read_status(db)["status"]
        assert s["event"] == "bump" and s["freeze_class"] == "bump" and s["generation"] == gen0 + 1
        assert s["reconciled_generation"] != s["generation"]           # the observer must not pass
        await asyncio.sleep(0)
        a_minute_later(ib, c)                                          # R13: a newer connect beat
        assert await c.connect()
        s2_, ev = rg.read_status(db)["status"], rg.read_status(db)["events"]
        assert s2_["event"] == "reconciled" and s2_["freeze_class"] == "none"
        assert s2_["generation"] == s2_["reconciled_generation"] == c.session.connection_generation
        assert [e["seq"] for e in ev["events"]] == list(range(ev["events"][0]["seq"], ev["last_seq"] + 1))
        # the rows carry no account id, no money, no order/perm ids: fixed words and integers
        raw = json.dumps(rg.read_status(db))
        for bad in ("DU0000001", "U0000001", "permId", "orderId", "NetLiquidation", "avgCost", "price"):
            assert bad not in raw
        await c.aclose()
    run(go())


def test_a_mismatch_publishes_its_class_and_the_reader_never_writes(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        db = _db(tmp_path)
        last = rg.read_status(db)["events"]["last_seq"]
        ib.errorEvent.emit(-1, 1101, "connectivity restored, data lost", None)
        await asyncio.sleep(0)
        async with c.session._resync_lock:       # a resync already in flight (single-flight,
            pass                                 # spaced clock) publishes before the reconnect's
        ib.add_foreign(symbol="SPYX", action="SELL", qty=10, client_id=0, order_id=0)
        await c.connect()
        out = rg.read_status(db)
        s = out["status"]
        assert c.reconcile_freeze_reason()
        assert s["event"] == "frozen" and s["freeze_class"] == "mismatch_hold"
        assert s["reconciled_generation"] != s["generation"]            # the observer must not pass
        new = [e["event"] for e in out["events"]["events"] if e["seq"] > last]
        assert new[0] == "bump" and new[-2:] == ["bump", "frozen"]       # the 1101 bump ... the reconnect
        await c.aclose()
        c.orders.close()
        before = db.read_bytes()
        rg.read_status(db)
        assert db.read_bytes() == before                                 # mode=ro: nothing written
    run(go())


def test_the_event_sequence_survives_the_window_and_a_restart(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    at = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
    kw = dict(writer={"boot_id": "b", "pid": 1, "start": 2}, nonce="n", epoch_id="e", reconciled_generation=1,
              connected=True, upstream_lost=False, klass="none", at=at)
    st = SqliteOrderStore(tmp_path / "o.sqlite3")
    for g in range(1, rg.EVENTS_KEEP + 8):
        rg.publish(st, event="bump", generation=g, **kw)
    st.close()
    st = SqliteOrderStore(tmp_path / "o.sqlite3")                    # a restart: a new store, same file
    rg.publish(st, event="reconciled", generation=99, **kw)
    st.close()
    out = rg.read_status(tmp_path / "o.sqlite3")
    ev = out["events"]
    assert len(ev["events"]) == rg.EVENTS_KEEP and ev["last_seq"] == rg.EVENTS_KEEP + 8 == out["status"]["seq"]
    assert [e["seq"] for e in ev["events"]] == list(range(9, rg.EVENTS_KEEP + 9))
    assert out["status"]["event"] == "reconciled" and out["status"]["generation"] == 99


def test_the_reader_fails_closed_on_a_missing_db_and_never_creates_it(tmp_path):
    p = tmp_path / "nope.sqlite3"
    with pytest.raises(Exception):
        rg.read_status(p)
    assert not p.exists()


def test_freeze_class_names_each_freeze(tmp_path):
    gate, store, _, _ = _gate(tmp_path)
    assert rg.freeze_class(gate, 1, True, None) == "boot"
    gate.apply(rg.Verdict(ok=True), 1, lambda: 1)
    assert rg.freeze_class(gate, 1, True, None) == "none"
    assert rg.freeze_class(gate, 1, True, "account stream not live") == "stream"
    gate.on_bump()
    assert rg.freeze_class(gate, 1, True, None) == "bump"
    gate.apply(rg.Verdict(ok=False, reasons=["x mismatch"]), 1, lambda: 1)
    assert rg.freeze_class(gate, 1, True, None) == "mismatch_hold"
    assert set(rg.FREEZE_CLASSES) >= {"none", "boot", "bump", "unknown", "mismatch_hold", "stream"}
    store.close()


# --- the status heartbeat (lead ruling: <= 15 s, positive and unchanged only) ----------------

_HB = dict(writer={"boot_id": "b", "pid": 1, "start": 2}, nonce="n", epoch_id="e", generation=3,
           reconciled_generation=3, connected=True, upstream_lost=False, klass="none")


def _hb_store(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    return SqliteOrderStore(tmp_path / "o.sqlite3")


def test_heartbeat_refreshes_only_a_positive_unchanged_row_without_new_seq(tmp_path):
    from datetime import timedelta
    t0 = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
    st = _hb_store(tmp_path)
    rg.publish(st, event="reconciled", at=t0, **_HB)
    before = rg.read_status(tmp_path / "o.sqlite3")
    assert rg.heartbeat(st, at=t0 + timedelta(seconds=10), **_HB) == "heartbeat"
    after = rg.read_status(tmp_path / "o.sqlite3")
    assert after["events"] == before["events"]                                   # tail untouched
    s = after["status"]
    assert s["seq"] == before["status"]["seq"] == after["events"]["last_seq"] == after["events"]["events"][-1]["seq"]
    assert s["event"] == "reconciled" and s["updated_at"] == t0.isoformat()
    assert s["heartbeat_at"] == (t0 + timedelta(seconds=10)).isoformat()
    st.close()


@pytest.mark.parametrize("change", [dict(connected=False), dict(upstream_lost=True), dict(reconciled_generation=2),
                                    dict(klass="stream"), dict(klass="bump")])
def test_heartbeat_never_refreshes_a_non_positive_state(tmp_path, change):
    from datetime import timedelta
    t0 = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
    st = _hb_store(tmp_path)
    bad = dict(_HB, **change)
    rg.publish(st, event="frozen", at=t0, **bad)
    before = rg.read_status(tmp_path / "o.sqlite3")
    assert rg.heartbeat(st, at=t0 + timedelta(seconds=10), **bad) == "stale"
    assert rg.read_status(tmp_path / "o.sqlite3") == before                     # it goes stale = HOLD
    # a positive row whose state silently turned non-positive: a "frozen" event, never a refresh
    rg.publish(st, event="reconciled", at=t0, **_HB)
    assert rg.heartbeat(st, at=t0 + timedelta(seconds=20), **bad) == "frozen"
    s = rg.read_status(tmp_path / "o.sqlite3")["status"]
    assert s["event"] == "frozen" and s["heartbeat_at"] == s["updated_at"] == (t0 + timedelta(seconds=20)).isoformat()
    st.close()


def test_heartbeat_publishes_reconciled_when_the_stream_proof_turns_positive_or_the_writer_changed(tmp_path):
    from datetime import timedelta
    t0 = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
    st = _hb_store(tmp_path)
    rg.publish(st, event="reconciled", at=t0, **dict(_HB, klass="stream"))
    seq = rg.read_status(tmp_path / "o.sqlite3")["status"]["seq"]
    assert rg.heartbeat(st, at=t0 + timedelta(seconds=10), **_HB) == "reconciled"
    s = rg.read_status(tmp_path / "o.sqlite3")
    assert s["status"]["seq"] == seq + 1 and s["status"]["event"] == "reconciled"
    assert s["status"]["freeze_class"] == "none" and s["events"]["events"][-1]["event"] == "reconciled"
    assert rg.heartbeat(st, at=t0 + timedelta(seconds=20), **dict(_HB, nonce="other")) == "reconciled"
    assert rg.read_status(tmp_path / "o.sqlite3")["status"]["nonce"] == "other"
    st.close()


def test_status_and_events_commit_together_or_not_at_all(tmp_path):
    t0 = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
    st = _hb_store(tmp_path)
    rg.publish(st, event="reconciled", at=t0, **_HB)
    before = rg.read_status(tmp_path / "o.sqlite3")
    with pytest.raises(Exception):
        st.put_states({rg.EVENTS_ROW: "{}", rg.STATUS_ROW: object()}, at=t0)  # the 2nd row cannot bind
    assert rg.read_status(tmp_path / "o.sqlite3") == before                     # the 1st was rolled back
    st.close()


def test_the_bots_idle_loop_heartbeats_while_reconciled_and_stops_when_disconnected(tmp_path, monkeypatch, s2):
    from datetime import timedelta

    async def go():
        ib, c = await _sent_and_filled(tmp_path, monkeypatch)
        n = len(ib.placed)
        db = _db(tmp_path)
        t = {"now": datetime(2027, 1, 4, 15, tzinfo=timezone.utc)}
        c._clock = lambda: t["now"]
        assert c.GATE_HEARTBEAT_S <= 15

        async def idle_pass():
            c.session._wake.set()                   # the supervisor's existing idle wait returns
            for _ in range(5):
                await asyncio.sleep(0)

        await idle_pass()
        s0 = rg.read_status(db)
        assert s0["status"]["freeze_class"] == "none" and s0["status"]["heartbeat_at"] == t["now"].isoformat()
        t["now"] += timedelta(seconds=5)
        await idle_pass()
        assert rg.read_status(db) == s0                                          # throttled
        t["now"] += timedelta(seconds=10)
        await idle_pass()
        s1 = rg.read_status(db)
        assert s1["status"]["heartbeat_at"] == t["now"].isoformat()
        assert s1["status"]["seq"] == s0["status"]["seq"] and s1["events"] == s0["events"]
        ib.disconnect()                                                          # the daily restart
        bumped = rg.read_status(db)
        assert bumped["status"]["event"] == "bump" and bumped["status"]["freeze_class"] == "bump"
        c._gate_heartbeat()                                                      # even called directly
        t["now"] += timedelta(seconds=30)
        c._gate_heartbeat()
        assert rg.read_status(db)["status"] == bumped["status"]                  # never refreshed: stale
        assert len(ib.placed) == n and ib.cancelled == []
        await c.aclose()
    run(go())
