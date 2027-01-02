"""Risk on d57e38f (31 Dec 2026), the evidence conditions on the detached-parent stop:
Q2 a fresh executions proof from the raw wrapper rows (request-scoped, one end, one
generation, no live same-account execution since, at most 60 s old through the commit);
Q4 the cohort's fees present and well formed; Q5 no execution of the pinned account is
dropped; Q3 the insert-only provenance anchor; the D evidence file (canonical JSON, every
field equal to the durable rows, its sha256 bound into the audit and the anchor).
Real ib_async 2.1.0 wrapper (no network) and the production store. Synthetic fixtures only."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from stock_agent.ibkr import bracket
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests import ibkr_exec_wire
from tests.test_ibkr_detached_stop_store import (DETACHED, _cbf, _ev, _evidence, _fpath, _freeze_audit, _group,
                                                 _probe, _proof, _ready, _roll, _sql, _unknown, rolled)  # noqa: F401
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_real_store_writes import _no_sends, changed, snapshot
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401


@pytest.fixture(autouse=True)
def _exec_wire(monkeypatch):
    ibkr_exec_wire.install(monkeypatch)


# --- Q2: the raw rows on the real ib_async 2.1.0 wrapper ---------------------------------


def _sdk_exec():
    ib_async = pytest.importorskip("ib_async")
    from stock_agent.ibkr.client import IbkrClient

    ib = ib_async.IB()
    me = SimpleNamespace(session=SimpleNamespace(connection_generation=3), account="MOCKACCT", _raw_exec_log=[],
                         _raw_exec_n=0, _exec_seq=0)
    IbkrClient._install_raw_exec(me, ib.wrapper)
    IbkrClient._install_raw_exec(me, ib.wrapper)          # never wrapped twice
    return ib_async, ib, me


def _row(ib_async, exec_id, *, acct="MOCKACCT", perm=500):
    c = ib_async.Contract(conId=99, secType="STK", symbol="MOCK")
    e = ib_async.Execution(execId=exec_id, permId=perm, orderId=10, clientId=4, orderRef="ref", acctNumber=acct,
                           side="BOT", shares=1.0, price=9.0)
    return c, e


def test_q2_request_rows_are_copied_before_the_sdk_dedup_on_the_real_wrapper():
    async def go():                      # the real Wrapper.startReq needs a running loop
        ib_async, ib, me = _sdk_exec()
        w = ib.wrapper
        fut = w.startReq(7)
        w.execDetails(7, *_row(ib_async, "e.1"))
        w.execDetails(7, *_row(ib_async, "e.1"))          # the same execId twice: both raw rows kept
        w.execDetailsEnd(7)
        assert fut.done() and len(fut.result()) == 2
        return me
    me = asyncio.run(go())
    rows = [r for r in me._raw_exec_log if not r.get("end")]
    assert [(r["req"], r["live"], r["exec_id"], r["gen"], r["account"]) for r in rows] == [
        (7, False, "e.1", 3, "MOCKACCT")] * 2
    assert [r["req"] for r in me._raw_exec_log if r.get("end")] == [7]
    assert me._exec_seq == 0                              # request rows never count as live


def test_q2_a_live_same_account_or_unscoped_execution_moves_the_sequence():
    async def go():                      # the real wrapper inside a running loop
        ib_async, ib, me = _sdk_exec()
        w = ib.wrapper
        seqs = []
        w.execDetails(-1, *_row(ib_async, "l.1"))
        seqs.append(me._exec_seq)
        w.execDetails(-1, *_row(ib_async, "l.2", acct="OTHERACCT"))  # another account: no move
        seqs.append(me._exec_seq)
        w.execDetails(-1, *_row(ib_async, "l.3", acct=""))           # no account: moves
        seqs.append(me._exec_seq)
        return me, seqs
    me, seqs = asyncio.run(go())
    assert seqs == [1, 1, 2]
    assert all(r["live"] for r in me._raw_exec_log)


# --- Q2: the proof on the production client ----------------------------------------------


def _in_client(w, fn):
    out = []
    _probe(w, after=lambda c: out.append(fn(c)))
    return out[0]


@pytest.mark.parametrize("case", ["second_end", "foreign_req", "sdk_differs"])
def test_q2_a_request_with_an_ambiguous_end_or_unmatched_rows_is_no_proof(rolled, case):
    execs = list(rolled.ib.executions)

    def extra(wr, req):
        if case == "second_end":
            wr.execDetailsEnd(req + 1)
        elif case == "foreign_req":
            f = execs[0] if execs else None
            if f is not None:
                wr.execDetails(req + 1, f.contract, f.execution)
            wr.execDetailsEnd(req + 1)
        else:                                       # a raw request row the SDK answer lacks
            ex = SimpleNamespace(execId="raw-only.1", permId=1, orderId=1, clientId=1, orderRef="x",
                                 acctNumber="OTHERACCT", side="BOT", shares=1.0, price=1.0)
            wr.execDetails(req, SimpleNamespace(conId=1, secType="STK"), ex)

    def go(c):
        rolled.ib.exec_wire_extra = extra
        try:
            return run(c._exec_proof())
        finally:
            rolled.ib.exec_wire_extra = None
    _fills, proof, why = _in_client(rolled, go)
    assert proof is None and why in ("the executions request's end is missing or ambiguous",
                                     "the executions request's raw rows do not match its answer"), why


def test_q2_a_live_execution_after_the_request_or_61_s_voids_the_proof(rolled):
    def go(c):
        _f, proof, why = run(c._exec_proof())
        assert why is None and c._exec_proof_gap(proof) is None
        out = []
        other = SimpleNamespace(contract=SimpleNamespace(conId=5, secType="STK"),
                                execution=SimpleNamespace(execId="o.1", permId=9, orderId=0, clientId=0, orderRef="",
                                                          acctNumber="OTHERACCT", side="BOT", shares=1, price=1))
        ibkr_exec_wire.live_exec(c.ib, other)                       # another account: still usable
        out.append(c._exec_proof_gap(proof))
        c.skip += 59
        out.append(c._exec_proof_gap(proof))
        c.skip += 2
        out.append(c._exec_proof_gap(proof))                         # 61 s: the hard ceiling
        _f, proof, _w = run(c._exec_proof())
        mine = copy.deepcopy(other)
        mine.execution.acctNumber = c.account
        ibkr_exec_wire.live_exec(c.ib, mine)
        out.append(c._exec_proof_gap(proof))
        return out
    assert _in_client(rolled, go) == [None, None, "the executions request is older than its 60 s limit",
                                      "an execution arrived after this connection's executions request"]


def test_q2_the_read_takes_its_own_proof_and_d_rechecks_it_at_the_commit(tmp_path, monkeypatch, s2):
    """D's read on a detached stop carries its own executions proof; a live same-account
    execution between the read and the commit refuses D before its audit record."""
    from stock_agent.ibkr.client import IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    real, calls = IbkrClient._clear_identity, []

    def ident(self, g):
        calls.append(1)
        if len(calls) == 2:                                          # the pre-commit compare
            self._exec_seq += 1
        return real(self, g)
    monkeypatch.setattr(IbkrClient, "_clear_identity", ident)
    before = snapshot(w)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "an execution arrived after this connection's executions request" in body["error"], body
    assert changed(before, snapshot(w)) == [] and _freeze_audit(w) == ([], None) and _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


# --- Q5 / Q4: the cohort's rows and fees --------------------------------------------------


def _gap(w, *, fills=None, rows=None, holds=None):
    """_cohort_gap with the read's proof from ``fills`` (raw rows), the journal rows edited
    by ``rows`` and the in-process fee book edited by ``holds``; the aged cohort is the
    completed D proof's."""
    def go(c):
        g = c.bracket_group("SPYX")
        if rows is not None:
            real = c.fills.exec_rows
            c.fills.exec_rows = lambda perm: rows([dict(r) for r in real(perm)])
        if holds is not None:
            holds(c)
        proof = _proof(c, fills(c)) if fills is not None else c._gen_execs   # Risk S1: explicit, no fallback
        return c._cohort_gap(g, proof, aged=c._anchor_gap(g)[0])
    return _in_client(w, go)


def _fresh_world(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    execs = list(w.ib.executions)
    _roll(w)
    w.ib.executions = execs
    from tests.test_ibkr_detached_stop_store import _pin
    _pin(w)
    return w, execs


@pytest.mark.parametrize("case, want", [
    ("other_perm", "not this parent's (no execution is dropped)"),
    ("liquidation", "not this parent's (no execution is dropped)"),
    ("unscoped", "carries no account"),
    ("other_acct_same_perm", "collides with this bracket's ids"),
    ("other_acct_same_exec", "collides with this bracket's ids"),
    ("other_acct_benign", None),
    ("price", "price differs"),
])
def test_q5_no_pinned_account_execution_is_dropped(tmp_path, monkeypatch, s2, case, want):
    w, execs = _fresh_world(tmp_path, monkeypatch, s2)
    assert _gap(w, fills=lambda c: list(execs)) is None

    def fills(c):
        f = copy.deepcopy(execs[0])
        e = f.execution
        if case == "other_perm":
            e.execId, e.permId = "x.1", int(e.permId) + 7
        elif case == "liquidation":
            e.liquidation = 1
            return [f]
        elif case == "unscoped":
            e.acctNumber = ""
        elif case.startswith("other_acct"):
            e.acctNumber = "OTHERACCT"
            if case == "other_acct_benign":
                e.execId, e.permId = "x.2", int(e.permId) + 9
            elif case == "other_acct_same_perm":
                e.execId = "x.3"
        elif case == "price":
            e.price = float(e.price) + 1
            return [f]
        return [*execs, f]
    got = _gap(w, fills=fills)
    assert (got is None) if want is None else (got is not None and want in got), got


@pytest.mark.parametrize("case", ["none", "unset", "currency", "pending", "corrected"])
def test_q4_each_cohort_fee_is_present_finite_usd_and_settled(rolled, case):
    from stock_agent.ibkr.fills import UNSET_DOUBLE, correction_key
    assert _gap(rolled) is None
    rows = holds = None
    if case in ("none", "unset", "currency"):
        val = {"none": (None, "USD"), "unset": (UNSET_DOUBLE, "USD"), "currency": (1.0, "EUR")}[case]
        rows = lambda rs: [{**r, "commission": val[0], "commission_currency": val[1]} for r in rs]  # noqa: E731
    else:
        def holds(c):
            eid = correction_key(str(c.fills.exec_rows(int(c.bracket_group("SPYX")["parent_fill"]["perm"]))[0]["exec_id"]))
            if case == "pending":
                c.holds.execs[eid] = SimpleNamespace(commission=None)
            else:
                c.holds.execs[f"{eid}#fix1"] = SimpleNamespace(commission=1)
    got = _gap(rolled, rows=rows, holds=holds)
    assert got is not None and "fee" in got, got


# --- Q3: the provenance anchor -------------------------------------------------------------


def test_q3_a_legacy_stop_with_no_anchor_and_no_evidence_is_unknown(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    st = w.store()
    try:
        st.bracket_set_oca("sa-b-1", w.digest)        # an operator pin alone (no provenance)
    finally:
        st.close()
    _unknown(_probe(w), "no provenance anchor")


def _anchor(w):
    st = w.store()
    try:
        return json.loads(st.get_state("perm_prov:sa-b-1-sl"))
    finally:
        st.close()


def test_q3_d_writes_the_legacy_anchor_bound_to_its_evidence(rolled):
    a = _anchor(rolled)
    (rec,) = _freeze_audit(rolled)[0]
    assert a["mode"] == "legacy" and a["evidence_sha256"] == rec["evidence_sha256"] and a["cohort"] == rec["cohort"]
    assert a["stop_perm"] == rolled.stop_perm and a["parent_order_id"] == _group(rolled)["parent_id"]


@pytest.mark.parametrize("case", ["identity", "no_cleared_audit", "audit_other_sha", "mode"])
def test_q3_re_arm_and_start_need_the_matching_completed_d_proof(rolled, case):
    if case in ("identity", "mode"):
        a = _anchor(rolled)
        a.update(stop_perm=a["stop_perm"] + 1) if case == "identity" else a.update(mode="operator")
        _sql(rolled, "UPDATE adapter_state SET value=? WHERE key='perm_prov:sa-b-1-sl'", json.dumps(a))
    else:
        audit, _why = _freeze_audit(rolled)
        recs = [dict(r) for r in audit]
        if case == "no_cleared_audit":
            recs = [{**r, "state": "stopped"} for r in recs]
        else:
            recs = [{**r, "evidence_sha256": "0" * 64} for r in recs]
        apath = wil.freeze_audit_path(_fpath(rolled))
        wil._write(apath, recs)
    _unknown(_probe(rolled), "provenance")


def test_q3_the_store_anchor_is_insert_only(rolled):
    from datetime import datetime, timezone
    st = rolled.store()
    try:
        first = st.get_state("perm_prov:sa-b-1-sl")
        assert st.put_state_once("perm_prov:sa-b-1-sl", "{}", at=datetime.now(timezone.utc)) == first
        assert st.put_state_once("perm_prov:new", "v1", at=datetime.now(timezone.utc)) == "v1"
        assert st.put_state_once("perm_prov:new", "v2", at=datetime.now(timezone.utc)) == "v1"
    finally:
        st.close()


def test_q3_an_automatic_linked_pin_writes_the_linked_anchor_first(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=False)
    a = _anchor(w)
    assert a["mode"] == "linked" and a["stop_perm"] == w.stop_perm and a["stop_ref"] == "sa-b-1-sl"


# --- the D evidence file ---------------------------------------------------------------------


def _refused(w, s2, args, want):
    before = snapshot(w)
    code, body = _cbf(w, *args, pin=True)
    assert code == 1 and want in body.get("error", ""), body
    assert changed(before, snapshot(w)) == [] and _freeze_audit(w) == ([], None) and _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


@pytest.mark.parametrize("case, want", [
    ("not_canonical", "not canonical JSON"), ("not_json", "not valid JSON"),
    ("unknown_field", "missing or unknown"), ("missing_field", "missing or unknown"),
    ("version", "version is not 1"), ("bool_id", "not a positive integer"), ("empty_cohort", "cohort is empty"),
    ("repeat", "repeats an execution"), ("fee_text", "cohort row is malformed"),
])
def test_d_evidence_malformed_refuses_with_nothing_written(tmp_path, monkeypatch, s2, case, want):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    good = json.loads(open(_evidence(w), "rb").read())
    raw = None
    over: dict = {}
    if case == "not_canonical":
        raw = json.dumps(good, sort_keys=True, indent=1).encode()
    elif case == "not_json":
        raw = b"{not json"
    elif case == "unknown_field":
        raw = json.dumps({**good, "note": "x"}, sort_keys=True, separators=(",", ":")).encode()
    elif case == "missing_field":
        over["prior_linked_parent_id"] = None
    elif case == "version":
        over["version"] = 2
    elif case == "bool_id":
        over["con_id"] = True
    elif case == "empty_cohort":
        over["cohort"] = []
    elif case == "repeat":
        over["cohort"] = good["cohort"] * 2
    else:
        over["cohort"] = [{**good["cohort"][0], "commission": "1.0"}]
    _refused(w, s2, ["--evidence", _evidence(w, raw=raw, **over)], want)


@pytest.mark.parametrize("field", ["stop_ref", "account_fp", "con_id", "client_id", "parent_order_id", "parent_perm",
                                   "stop_order_id", "stop_perm", "prior_linked_parent_id", "fee", "currency",
                                   "extra_exec", "freeze_sha256"])
def test_d_evidence_each_field_must_equal_the_durable_rows(tmp_path, monkeypatch, s2, field):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    good = json.loads(open(_evidence(w), "rb").read())
    co = good["cohort"]
    over = {"stop_ref": {"stop_ref": "sa-b-2-sl"}, "account_fp": {"account_fp": "fp:000000000000"},
            "fee": {"cohort": [{**co[0], "commission": co[0]["commission"] + 0.01}]},
            "currency": {"cohort": [{**co[0], "currency": "EUR"}]},
            "extra_exec": {"cohort": [*co, {"exec_id": "x.9", "commission": 1.0, "currency": "USD"}]},
            "freeze_sha256": {"freeze_sha256": hashlib.sha256(b"other").hexdigest()}}.get(field)
    if over is None:
        over = {field: good[field] + 1}
    want = "the evidence's freeze hash is not the given one" if field == "freeze_sha256" else ""
    path = _evidence(w, **over)
    _refused(w, s2, ["--evidence", path], want or "refused")
    if field != "freeze_sha256":                    # the field check itself names the mismatch
        ev = json.loads(open(path, "rb").read())
        why = _in_client(w, lambda c: c._evidence_gap(c.bracket_group("SPYX"), ev))
        assert why is not None and "evidence" in why, why
        assert _in_client(w, lambda c: c._evidence_gap(c.bracket_group("SPYX"), good)) is None


def test_d_without_evidence_on_a_legacy_stop_refuses(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    _refused(w, s2, [], "refused")


def test_d_binds_the_evidence_file_sha256_into_the_audit_and_the_anchor(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    path = _evidence(w)
    sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
    code, body = _cbf(w, "--evidence", path, pin=True)
    assert code == 0, body
    (rec,) = _freeze_audit(w)[0]
    assert rec["state"] == "cleared" and rec["evidence_sha256"] == sha and _anchor(w)["evidence_sha256"] == sha
    assert _probe(w) == (Protection.PROTECTED, DETACHED)
    _no_sends(w, s2)


def test_d_an_anchor_that_does_not_read_back_stops_with_e_required(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    monkeypatch.setattr(SqliteOrderStore, "put_state_once", lambda self, k, v, *, at: '{"mode":"other"}')
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "STOPPED after its audit record" in body["error"] and "E_REQUIRED" in body["error"], body
    (rec,) = _freeze_audit(w)[0]
    assert rec["state"] == "stopped" and "provenance anchor conflicts" in rec["stopped"]
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w))
    _no_sends(w, s2)


def test_d_parse_is_strict_about_the_exact_bytes():
    from stock_agent.ibkr.client import parse_d_evidence
    ev = {"version": 1, "stop_ref": "r-sl", "account_fp": "fp:1", "con_id": 1, "client_id": 2, "parent_order_id": 3,
          "parent_perm": 4, "stop_order_id": 5, "stop_perm": 6, "prior_linked_parent_id": 3,
          "cohort": [{"exec_id": "e.1", "commission": 1.0, "currency": "USD"}], "freeze_sha256": "a" * 64}
    raw = json.dumps(ev, sort_keys=True, separators=(",", ":")).encode()
    got, sha, why = parse_d_evidence(raw)
    assert why is None and got == ev and sha == hashlib.sha256(raw).hexdigest()
    assert parse_d_evidence(raw + b"\n")[2] == "the evidence file is not canonical JSON"
    assert parse_d_evidence(b"")[2] is not None and parse_d_evidence(None)[2] is not None
    assert bracket.STOP_SUFFIX == "-sl"
