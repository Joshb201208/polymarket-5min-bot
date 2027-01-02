"""Lead review LR1-LR6 and Risk RQ1 on the uncommitted detached-stop work (31 Dec 2026):
LR1 a linked anchor alone never qualifies an aged-out cohort; LR2 the D-only evidence slot
never outlives its call; LR3 the 60 s run from the request's start; LR4 every failure after
D's audit record is STOP / E_REQUIRED; LR5 D's "linked" anchor only on the strict link rule;
LR6 overlapping executions requests are UNKNOWN; RQ1 rehearse runs D's exact pre-write
evaluation on --evidence with nothing written. Synthetic fixtures only."""

from __future__ import annotations

import copy
import io
import json
from types import SimpleNamespace

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests import ibkr_exec_wire
from tests.test_ibkr_detached_stop_store import (DETACHED, _cbf, _ev, _evidence, _fpath, _freeze_audit, _group,
                                                 _probe, _ready, _roll, _sql, _unknown, rolled)  # noqa: F401
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_real_store_writes import FREEZE_SHA, _no_sends, _readback, changed, snapshot
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401

AGED = "an aged-out cohort needs the reviewed freeze clear's completed evidence"


@pytest.fixture(autouse=True)
def _exec_wire(monkeypatch):
    ibkr_exec_wire.install(monkeypatch)


def _in_client(w, fn):
    out = []
    _probe(w, after=lambda c: out.append(fn(c)))
    return out[0]


def _d_direct(w, evidence, after=None):
    """D called on one client of a new process (the verb's own arguments), then ``after``."""
    from stock_agent.ibkr.client import BrokerError
    c = w.factory(w.config)
    try:
        try:
            res = run(c.clear_bracket_freeze(by="operator", proof="independent readback (test)",
                                             freeze_sha256=FREEZE_SHA, symbol="SPYX", qty="1", stop_price="40.0",
                                             stop_perm=w.stop_perm, oca_digest=w.digest, evidence=evidence))
        except BrokerError as e:
            res = e
        return res, (None if after is None else after(c))
    finally:
        run(c.aclose())
        c.orders.close()
        c.fills.close()


def _ev_bytes(w, **over):
    return open(_evidence(w, **over), "rb").read()


# --- LR1 -----------------------------------------------------------------------------------


def test_lr1_a_linked_anchor_alone_never_qualifies_an_aged_out_cohort(rolled):
    """The committed anchor turned "linked" (no cohort) and no completed reviewed clear on
    record: provenance holds, but the aged-out cohort is UNKNOWN (was: the midnight rule and
    fee presence alone)."""
    a = json.loads(_in_client(rolled, lambda c: c.orders.get_state("perm_prov:sa-b-1-sl")))
    a = {k: v for k, v in a.items() if k not in ("cohort", "evidence_sha256")}
    a["mode"] = "linked"
    _sql(rolled, "UPDATE adapter_state SET value=? WHERE key='perm_prov:sa-b-1-sl'", json.dumps(a))
    wil._write(wil.freeze_audit_path(_fpath(rolled)), [])
    assert _in_client(rolled, lambda c: c._anchor_gap(c.bracket_group("SPYX"))) == (None, None)
    _unknown(_probe(rolled), AGED)


# --- LR2 -----------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["refused", "stopped", "cleared"])
def test_lr2_the_d_evidence_slot_is_cleared_on_every_exit(tmp_path, monkeypatch, s2, case):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    good = json.loads(_ev_bytes(w))
    ev = _ev_bytes(w, cohort=[{**good["cohort"][0], "commission": 9.0}]) if case == "refused" else _ev_bytes(w)
    if case == "stopped":
        monkeypatch.setattr(SqliteOrderStore, "put_state_once", lambda self, k, v, *, at: '{"mode":"other"}')
    seen = []
    from stock_agent.ibkr.client import IbkrClient
    real = IbkrClient._d_evaluate

    async def spy(self, **kw):
        try:
            return await real(self, **kw)
        finally:
            seen.append(self._d_legacy is not None)             # set while D evaluates
    monkeypatch.setattr(IbkrClient, "_d_evaluate", spy)
    def after_d(c):
        slot = c._d_legacy
        if not c.session.connection_generation:
            run(c._started())                   # Security S8: an offline refusal never connected
        return slot, run(c._group_protection(c.bracket_group("SPYX")))
    res, after = _d_direct(w, ev, after=after_d)
    # Security S8 on 25c56c4: a field refusal is offline, before the start and the slot
    assert seen == [case != "refused"]
    slot, prot = after
    assert slot is None, slot                                     # nothing provisional after the call
    if case == "cleared":
        assert isinstance(res, dict) and prot == (Protection.PROTECTED, DETACHED)
    else:
        assert not isinstance(res, dict)
        _unknown(prot, "provenance")                              # the evidence no longer evaluates


# --- LR3 -----------------------------------------------------------------------------------


def test_lr3_the_60_s_run_from_before_the_request_was_sent(rolled):
    def go(c):
        out = []

        def slow(wr, req):
            c.skip += 61                                       # the request itself took 61 s
        c.ib.exec_wire_extra = slow
        try:
            _f, proof, why = run(c._exec_proof())
        finally:
            c.ib.exec_wire_extra = None
        out.append((why, proof["mono"] - proof["start"] >= 61))
        out.append(c._exec_proof_gap(proof))                   # fresh completion, stale start
        _f, proof, _w = run(c._exec_proof())
        out.append(c._exec_proof_gap(proof))
        out.append(c._exec_proof_gap({**proof, "start": proof["mono"] + 1}))
        out.append(c._exec_proof_gap({k: v for k, v in proof.items() if k != "start"}))
        return out
    assert _in_client(rolled, go) == [
        (None, True), "the executions request is older than its 60 s limit", None,
        "the executions request's start and completion are unordered",
        "the executions request's start or completion time is unreadable"]


def test_lr3_a_clock_running_backwards_during_the_request_is_no_proof(rolled):
    def go(c):
        real = c.session._mono

        def back(wr, req):                     # the completion reading before the start's
            t = real()
            c.session._mono = lambda: t - 5
        c.ib.exec_wire_extra = back
        try:
            return run(c._exec_proof())[1:]
        finally:
            c.ib.exec_wire_extra = None
            c.session._mono = real
    proof, why = _in_client(rolled, go)
    assert proof is None and why == "the executions request's start and completion are unordered"


def test_lr3_the_midnight_rule_stays_on_the_completion_instant(rolled):
    def go(c):
        g, seen = c.bracket_group("SPYX"), []
        proof = {**c._gen_execs, "start": c._gen_execs["mono"] - 5}
        real = c._execs_done_at
        c._execs_done_at = lambda m: (seen.append(m), real(m))[1]
        try:
            return c._cohort_gap(g, proof, aged=c._anchor_gap(g)[0]), list(seen), proof["mono"]
        finally:
            c._execs_done_at = real
    why, seen, mono = _in_client(rolled, go)
    assert why is None and seen == [mono]


# --- LR4 -----------------------------------------------------------------------------------


@pytest.mark.parametrize("case, words", [
    ("set_oca_raises", "OCA pin did not read back"),
    ("pin_failed_write_fails", "OCA pin did not read back"),
    ("freeze_read_fails", "the stored freeze could not be read"),
    ("freeze_write_fails", "the stored freeze could not be rewritten"),
    ("cleared_write_fails", "the cleared audit record could not be written"),
])
def test_lr4_every_failure_after_the_audit_record_is_stop_e_required(tmp_path, monkeypatch, s2, case, words):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    apath = wil.freeze_audit_path(_fpath(w))
    real_write, real_rf, real_wf = wil._write, wil.read_freezes, wil.write_freezes
    state = {"audit": False}

    def write(path, recs):
        if str(path) == str(apath):
            states = [r.get("state") for r in recs]
            if state["audit"] and case == "pin_failed_write_fails" and "pin_failed" in states:
                raise OSError("disk")
            if case == "cleared_write_fails" and "cleared" in states:
                raise OSError("disk")
            state["audit"] = True
        return real_write(path, recs)

    def oops(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(wil, "_write", write)
    if case in ("set_oca_raises", "pin_failed_write_fails"):
        monkeypatch.setattr(SqliteOrderStore, "bracket_set_oca", oops)
    if case == "freeze_read_fails":
        monkeypatch.setattr(wil, "read_freezes", lambda p: oops() if state["audit"] else real_rf(p))
    if case == "freeze_write_fails":
        monkeypatch.setattr(wil, "write_freezes", lambda p, f: oops() if state["audit"] else real_wf(p, f))
    code, body = _cbf(w, *_ev(w), pin=True)
    for name, fn in (("_write", real_write), ("read_freezes", real_rf), ("write_freezes", real_wf)):
        monkeypatch.setattr(wil, name, fn)                     # the real files again (no undo)
    assert code == 1, body
    err = body["error"]
    assert "STOPPED after its audit record" in err and "E_REQUIRED" in err and words in err, body
    (rec,) = _freeze_audit(w)[0]
    want = {"set_oca_raises": "pin_failed", "pin_failed_write_fails": "clearing"}.get(case, "stopped")
    assert rec["state"] == want, rec                       # a pending record: entries stay held
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w)) or case == "cleared_write_fails"
    code, body = _cbf(w, *_ev(w), pin=True)                # never retried over it
    assert code == 1 and "refused" in body["error"], body
    _no_sends(w, s2)


# --- LR5 -----------------------------------------------------------------------------------


def test_lr5_d_writes_a_linked_anchor_only_on_the_strict_link_rule(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.client import IbkrClient
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)       # linked, never pinned, no anchor
    _sql(w, "DELETE FROM adapter_state WHERE key LIKE 'perm_prov:%'")
    real = IbkrClient.__dict__["_stop_learn_gap"]
    monkeypatch.setattr(IbkrClient, "_stop_learn_gap", lambda self, t, r, g: "its account is not the pinned account")
    before = snapshot(w)
    code, body = _cbf(w, pin=True)
    assert code == 1 and "not strictly proved on this read" in body["error"], body
    assert changed(before, snapshot(w)) == [] and _freeze_audit(w) == ([], None)
    monkeypatch.setattr(IbkrClient, "_stop_learn_gap", real)        # the real rule again (no undo)
    code, body = _cbf(w, pin=True)
    assert code == 0, body
    a = json.loads(_in_client(w, lambda c: c.orders.get_state("perm_prov:sa-b-1-sl")))
    assert a["mode"] == "linked"
    _no_sends(w, s2)


# --- LR6 -----------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["other_starts_before_ends_inside", "other_inside_no_end", "other_inside_with_end",
                                  "other_same_rows"])
def test_lr6_an_overlapping_executions_request_is_unknown_never_its_rows(rolled, case):
    other = 99001

    def go(c):
        wr = c.ib.wrapper
        f = SimpleNamespace(contract=SimpleNamespace(conId=5, secType="STK"),
                            execution=SimpleNamespace(execId="ov.1", permId=9, orderId=0, clientId=0, orderRef="",
                                                      acctNumber=c.account, side="BOT", shares=1, price=1))
        if case == "other_starts_before_ends_inside":
            ibkr_exec_wire._futures(wr)[other] = True               # e.g. re-arm's own reqExecutions
            wr.execDetails(other, f.contract, f.execution)

        def extra(w2, req):
            if case != "other_starts_before_ends_inside":
                ibkr_exec_wire._futures(w2)[other] = True
            if case == "other_same_rows":
                for x in list(c.ib.executions) or [f]:
                    w2.execDetails(other, x.contract, x.execution)
            elif case != "other_starts_before_ends_inside":
                w2.execDetails(other, f.contract, copy.deepcopy(f.execution))
            if case in ("other_starts_before_ends_inside", "other_inside_with_end", "other_same_rows"):
                w2.execDetailsEnd(other)
                ibkr_exec_wire._futures(w2).pop(other, None)
        c.ib.exec_wire_extra = extra
        try:
            _fills, proof, why = run(c._exec_proof())
        finally:
            c.ib.exec_wire_extra = None
            ibkr_exec_wire._futures(wr).pop(other, None)
        return proof, why, c._exec_seq
    proof, why, _seq = _in_client(rolled, go)
    assert proof is None and why in ("the executions request's end is missing or ambiguous",
                                     "the executions request's raw rows do not match its answer"), why


# --- RQ1: rehearse with --evidence ---------------------------------------------------------


def _rehearse_ev(w, rb, ev_path, seen):
    from stock_agent.ibkr.client import IbkrClient

    def factory(config, store, fills):
        fills.our_client_id = w.settings.client_id
        c = IbkrClient(ib=w.ib, settings=w.settings, order_store=store, fill_journal=fills, poll_s=0.01,
                       clock=lambda: w.ib.now)
        c._bracket_confirm_s = 0.0
        from tests.test_ibkr_equity import skip_clock
        skip_clock(c)
        seen.append(c)
        return c
    out = io.StringIO()
    args = ["--by", "operator", "rehearse", "--readback", str(rb), "--interlock-sha256", wil.file_sha256(w.ipath),
            "--stop-perm", str(w.stop_perm), "--oca-digest", w.digest]
    if ev_path is not None:
        args += ["--evidence", ev_path]
    code = op.main(args, config=w.config, client_factory=w.factory, alert_factory=lambda cfg: w.alerts, out=out,
                   rehearse_factory=factory)
    text = out.getvalue()
    return code, text, json.loads(text.strip().splitlines()[-1])


D_ITEM = "clear-bracket-freeze pre-write evaluation (provisional, nothing written)"


def test_rq1_rehearse_with_evidence_passes_provisionally_and_writes_nothing(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    rb, _inv = _readback(w, tmp_path)
    path = _evidence(w)
    before, seen = snapshot(w), []
    code, text, body = _rehearse_ev(w, rb, path, seen)
    assert changed(before, snapshot(w)) == []                  # orders DB, state table, freeze, audit
    assert _freeze_audit(w) == ([], None) and _group(w)["oca_seen"] == ""
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w))
    items = {r["item"]: r for r in body["items"]}
    assert items[D_ITEM]["result"] == "PASS", body
    assert body["provisional"] == op.REHEARSE_PROVISIONAL == "PASS provisional: legacy evidence, re-proved in the real clear"
    assert f"{op.REHEARSE_PROVISIONAL}  {D_ITEM}" in text and "\nPASS  " not in "\n" + text
    assert code == 0 and body["ok"] is True, text
    assert [c._d_legacy for c in seen] == [None]               # LR2: never beyond its own call
    _unknown(_probe(w), "no provenance anchor")                # consumable by nothing: still no provenance
    _no_sends(w, s2)


def test_rq1_rehearse_with_a_mismatched_field_fails_with_the_evidence_reason(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    rb, _inv = _readback(w, tmp_path)
    good = json.loads(_ev_bytes(w))
    path = _evidence(w, cohort=[{**good["cohort"][0], "currency": "EUR"}])
    before, seen = snapshot(w), []
    code, _text, body = _rehearse_ev(w, rb, path, seen)
    assert changed(before, snapshot(w)) == []
    items = {r["item"]: r for r in body["items"]}
    assert items[D_ITEM]["result"] == "FAIL" and items[D_ITEM]["why"] == (
        "the evidence cohort is not exactly the parent's journalled executions and fees"), body
    assert code == 1 and body["ok"] is False
    assert [c._d_legacy for c in seen] == [None]


def test_rq1_rehearse_without_evidence_reports_the_missing_legacy_provenance(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    rb, _inv = _readback(w, tmp_path)
    code, _text, body = _rehearse_ev(w, rb, None, [])
    fixed = [r for r in body["items"] if r["item"].startswith("fixed bracket check")]
    assert fixed and all(r["result"] == "FAIL" and "no provenance anchor" in r["why"] for r in fixed), body
    assert D_ITEM not in {r["item"] for r in body["items"]} and "provisional" not in body and code == 1


def test_rq1_d_and_rehearse_share_one_evaluator():
    from stock_agent.ibkr.client import IbkrClient
    import inspect
    assert "self._d_evaluate(" in inspect.getsource(IbkrClient.clear_bracket_freeze)
    assert "self._d_evaluate(" in inspect.getsource(IbkrClient.rehearse_bracket_freeze)
    src = inspect.getsource(IbkrClient.rehearse_bracket_freeze)
    assert "_d_commit" not in src and "_write" not in src and "put_" not in src
