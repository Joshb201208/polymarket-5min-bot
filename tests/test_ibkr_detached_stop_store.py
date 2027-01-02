"""The detached-parent stop on the production store (lead / Risk / Security, 31 Dec 2026).

The host shape after IBKR's overnight roll, on the next day: one working stop, one openOrder
and one orderStatus (11 positional args), both parentId int 0, PreSubmitted; the filled
parent is no longer served and the executions request returns none (IB Gateway serves
executions since midnight only:
https://interactivebrokers.github.io/tws-api/executions_commissions.html). The OCA echo was
never pinned (oca_seen unset). The live order: rehearse (provisional, nothing persisted),
clear-bracket-freeze (the one audited pin), clear-all-writes-hold (consumes the pin), start.
Synthetic fixtures only (no real ids, accounts or prices)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.ibkr import bracket
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_real_store_writes import (_cawh, _cbf, _fpath, _freeze_audit, _group, _no_sends, _readback,
                                               _ready, _rearm_audit, _start, changed, snapshot)
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401

@pytest.fixture(autouse=True)
def _exec_wire(monkeypatch):
    """Risk Q2 on d57e38f: MiniIB's executions arrive through the wrapper's execDetails rows."""
    from tests import ibkr_exec_wire
    ibkr_exec_wire.install(monkeypatch)


DETACHED = ("one working GTC stop for exactly the position (detached parent: bound by the stop's permanent id), "
            "no other SELL")


def _next_weekday_after_midnight():
    """14:30 UTC on the first weekday after the next real UTC midnight (the journal's
    receipt times are real wall-clock times; make()'s gateway_beat_tz is UTC)."""
    day = datetime.now(timezone.utc).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc)


def _roll(w, *, now=None, legacy=True):
    """IBKR's overnight roll on the fake: the stop's parent link 0 on the SDK record and the
    broker's copy (so the orderStatus carries int 0 too), PreSubmitted, the filled parent
    no longer served, no executions; the clock on the next day."""
    g = _group(w)
    w.stop.order.parentId = 0
    w.ib.wire_order(w.stop).parentId = 0
    w.stop.order.parentPermId = 0
    w.ib.wire_order(w.stop).parentPermId = 0
    w.stop.orderStatus.status = "PreSubmitted"
    w.ib._trades = [t for t in w.ib._trades if t.order.orderId != g["parent_id"]]
    for f in w.ib.executions:          # their fee reports (a test serving them again gets them too)
        f.commissionReport.execId, f.commissionReport.commission = f.execution.execId, 1.0
        f.commissionReport.currency = "USD"
    w.ib.executions = []
    w.ib.now = now or _next_weekday_after_midnight()
    _fees(w)
    if legacy:                         # the host: its stop's perm has no provenance anchor (older build)
        _sql(w, "DELETE FROM adapter_state WHERE key LIKE 'perm_prov:%'")
    return g


def _journal(w):
    import sqlite3
    db = sqlite3.connect(w.data / "ibkr_fills.sqlite3")
    try:
        return db.execute("SELECT exec_id, commission, commission_currency FROM execs ORDER BY exec_id").fetchall()
    finally:
        db.close()


def _fees(w, fee=1.0, ccy="USD"):
    """The host fact (lead, 31 Dec): the parent's one journalled execution has its fee,
    present, finite and USD (synthetic amount)."""
    import sqlite3
    db = sqlite3.connect(w.data / "ibkr_fills.sqlite3")
    with db:
        db.execute("UPDATE execs SET commission=?, commission_currency=?", (fee, ccy))
    db.close()


def _rehearse(w, rb):
    from stock_agent.ibkr.client import IbkrClient

    def factory(config, store, fills):
        fills.our_client_id = w.settings.client_id
        c = IbkrClient(ib=w.ib, settings=w.settings, order_store=store, fill_journal=fills, poll_s=0.01,
                       clock=lambda: w.ib.now)
        c._bracket_confirm_s = 0.0
        from tests.test_ibkr_equity import skip_clock
        skip_clock(c)
        return c
    out = io.StringIO()
    code = op.main(["--by", "operator", "rehearse", "--readback", str(rb), "--interlock-sha256",
                    wil.file_sha256(w.ipath), "--stop-perm", str(w.stop_perm), "--oca-digest", w.digest],
                   config=w.config, client_factory=w.factory, alert_factory=lambda cfg: w.alerts, out=out,
                   rehearse_factory=factory)
    text = out.getvalue()
    return code, {ln[6:].split("  (")[0]: ln for ln in text.splitlines() if ln.startswith(("PASS  ", "FAIL  "))}


def test_the_live_shape_rehearse_then_d_then_rearm_then_start_reads_protected_detached(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    assert _group(w)["oca_seen"] == ""
    rb, _inv = _readback(w, tmp_path)
    before = snapshot(w)
    _code, items = _rehearse(w, rb)
    assert snapshot(w) == before                                         # rehearse persists nothing
    bracket_items = {k: v for k, v in items.items() if k.startswith("fixed bracket check")}
    # Risk Q3 on d57e38f: in the legacy route only D evaluates provisionally (on its evidence)
    assert bracket_items and all(v.startswith("FAIL") and "no provenance anchor" in v
                                 for v in bracket_items.values()), items
    assert _group(w)["oca_seen"] == ""
    code, body = _cbf(w, *_ev(w), pin=True)                              # D: the one audited pin
    assert code == 0, body
    assert body["result"]["cleared"] == ["bracket_unprotected"] and body["result"]["admission"] == "held"
    assert _group(w)["oca_seen"] == w.digest
    (rec,) = _freeze_audit(w)[0]
    assert rec["state"] == "cleared" and rec["pin"] == w.digest
    assert len(rec["evidence_sha256"]) == 64 and list(rec["cohort"]) == [r[0] for r in _journal(w)]
    rb, _inv = _readback(w, tmp_path)
    before = snapshot(w)
    _code, items = _rehearse(w, rb)                                      # after D: the committed provenance
    assert snapshot(w) == before
    bracket_items = {k: v for k, v in items.items() if k.startswith("fixed bracket check")}
    assert bracket_items and all(v.startswith("PASS") for v in bracket_items.values()), items
    assert items["re-arm: every position a pinned PROTECTED bracket, no other working order"].startswith("PASS"), items
    code, body = _cawh(w, rb)                                            # re-arm consumes the pin
    assert code == 0 and body["result"]["state"] == wil.REARMED, body
    assert _rearm_audit(w) == ["rearmed"]
    rec1, blocks, armed = _start(w)
    assert armed, (rec1, blocks)
    assert "bracket_unprotected" not in blocks
    c = w.factory(w.config)
    try:
        run(c.connect())
        assert run(c._group_protection(c.bracket_group("SPYX"))) == (Protection.PROTECTED, DETACHED)
    finally:
        run(c.aclose())
        c.orders.close()
        c.fills.close()
    _no_sends(w, s2)


# --- one fresh process's protection read on the rolled host --------------------------------


def _pin(w):
    """As D leaves the host: the reviewed freeze clear with the package's evidence file (the
    one audited OCA pin, the evidence bound in its audit and the stop's provenance anchor)."""
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 0, body


def _ev(w, **over):
    """D's --evidence argument on a rolled (detached) host; none on a linked one."""
    return ["--evidence", _evidence(w, **over)] if w.stop.order.parentId == 0 else []


def _evidence(w, *, raw=None, **over):
    """The package's D evidence file (canonical JSON, mode 0600) from the durable rows:
    synthetic ids only. ``over`` replaces fields (None drops one); ``raw`` writes bytes."""
    import os
    import sqlite3

    from stock_agent.ibkr.session import fingerprint
    from tests.test_ibkr_real_store_writes import FREEZE_SHA
    g = _group(w)
    perm = int((g.get("parent_fill") or {}).get("perm") or g.get("parent_perm") or 0)
    db = sqlite3.connect(w.data / "ibkr_fills.sqlite3")
    rows = db.execute("SELECT exec_id, commission, commission_currency FROM execs WHERE perm_id=?", (perm,)).fetchall()
    db.close()
    st = w.store()
    try:
        stop = st.lookup("sa-b-1-sl")
    finally:
        st.close()
    ev = {"version": 1, "stop_ref": "sa-b-1-sl", "account_fp": fingerprint(w.settings.account),
          "con_id": g["con_id"], "client_id": w.settings.client_id, "parent_order_id": g["parent_id"],
          "parent_perm": int(g.get("parent_perm") or perm), "stop_order_id": g["stop_id"],
          "stop_perm": int(stop.perm_id), "prior_linked_parent_id": g["parent_id"],
          "cohort": [{"exec_id": e, "commission": c, "currency": k} for e, c, k in rows], "freeze_sha256": FREEZE_SHA}
    for k, v in over.items():
        if v is None:
            ev.pop(k, None)
        else:
            ev[k] = v
    body = raw if raw is not None else json.dumps(ev, sort_keys=True, separators=(",", ":")).encode()
    box = w.data.parent / "evidence"                  # outside every durable root of snapshot()
    box.mkdir(exist_ok=True)
    path = box / f"evidence-{len(list(box.glob('evidence-*')))}.json"
    path.write_bytes(body)
    os.chmod(path, 0o600)
    return str(path)


def _sql(w, q, *a):
    st = w.store()
    st._db.execute(q, a)
    st.close()


def _probe(w, after=None):
    """A new process (new store, new journal) connects and reads the group's protection."""
    c = w.factory(w.config)
    try:
        run(c.connect())
        if after is not None:
            after(c)
        return run(c._group_protection(c.bracket_group("SPYX")))
    finally:
        run(c.aclose())
        c.orders.close()
        c.fills.close()


@pytest.fixture
def rolled(tmp_path, monkeypatch, s2):
    """The rolled host with its OCA echo durably pinned (as D leaves it)."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    w.g = _roll(w)
    _pin(w)
    assert _probe(w) == (Protection.PROTECTED, DETACHED)
    return w


def _unknown(got, *words):
    assert got[0] == Protection.UNKNOWN, got
    for word in words:
        assert word in got[1], got
    return got


def test_lead_mutation_the_durable_stop_perm_must_match(rolled):
    _sql(rolled, "UPDATE orders SET perm_id=perm_id+1000 WHERE client_order_id='sa-b-1-sl'")
    _unknown(_probe(rolled))


def test_lead_mutation_a_perm_written_in_this_process_is_refused(rolled):
    got = _probe(rolled, after=lambda c: c._perm_written.__setitem__("sa-b-1-sl", "a later broker read or event"))
    _unknown(got, "recorded by this process")


def test_lead_mutation_the_durable_parent_fill_must_be_there(rolled):
    _sql(rolled, "UPDATE bracket_groups SET parent_fill=NULL")
    _unknown(_probe(rolled))


def test_lead_mutation_the_reconciled_cohort_must_be_there(rolled):
    import sqlite3
    con = sqlite3.connect(str(rolled.data / "ibkr_fills.sqlite3"))
    con.execute("DELETE FROM execs")
    con.commit()
    con.close()
    _unknown(_probe(rolled))


def test_lead_mutation_a_completed_executions_request_on_this_connection_is_needed(rolled):
    def none(c):
        c._gen_execs = None

        async def no_proof(**kw):           # the read's own request completes without a proof
            return [], None, "test: no proof"
        c._exec_proof = no_proof
    # Risk S1 on 25c56c4: attempted and failed is its own state (never resync's proof instead)
    _unknown(_probe(rolled, after=none), "this read's executions request did not prove its rows")


def test_lead_mutation_the_read_needs_raw_rows_of_one_connection(rolled):
    from stock_agent.ibkr.client import IbkrClient
    real = IbkrClient._bracket_read

    async def no_wire(self, *a, **k):
        read = await real(self, *a, **k)
        read[0].wire = None
        return read
    rolled.monkeypatch.setattr(IbkrClient, "_bracket_read", no_wire)
    _unknown(_probe(rolled))


@pytest.mark.parametrize("status", ["Submitted", "PreSubmitted", "Cancelled"])
def test_lead_mutation_the_parent_must_be_absent_or_fully_filled(tmp_path, monkeypatch, s2, status):
    """A parent present in the read and not a full terminal Filled: UNKNOWN."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    parent = next(t for t in w.ib._trades if t.order.orderRef == "sa-b-1")
    _roll(w)
    _pin(w)
    parent.orderStatus.status = status
    w.ib._trades.append(parent)
    assert _probe(w)[0] != Protection.PROTECTED


def test_the_reconcile_gate_uses_the_same_helper(rolled):
    """The start's ReconcileGate callback passes the same detached proof: the rolled host
    reconciles (no bracket freeze at connect), and with the proof removed it does not."""
    seen = []

    def spy(c):
        seen.append((c.order_state_unknown_reason(), c.reconcile_freeze_reason(), sorted(c.session.entry_blocks)))
    _probe(rolled, after=spy)
    assert [x[:2] for x in seen] == [(None, None)]                       # reconciled
    from stock_agent.ibkr.client import IbkrClient
    rolled.monkeypatch.setattr(IbkrClient, "_detached_proof", lambda self, g, wire, *a, **k: "test: no proof")
    seen.clear()
    got = _probe(rolled, after=spy)
    assert seen[0][0] == "a bracket's protection is unknown" and seen[0][1] is not None
    assert got[0] == Protection.UNKNOWN and "test: no proof" in got[1]


# --- the aged-out cohort (Risk / Security) -------------------------------------------------


def _cohort(rolled, *, now, tz="UTC", rows_at=None, fill_at=None, extra_rows=0, gen_execs="keep", read_at=None):
    """_cohort_gap on a connected client of the rolled host. ``now``: the proven instant this
    generation's executions request completed at (lead L2); ``read_at``: the proven clock at
    the read (never what the judgement uses). The beat zone and receipt times as given."""
    from dataclasses import replace as dreplace
    out = []

    def go(c):
        c._execs_done_at = lambda mono: now if mono == c._gen_execs["mono"] else None
        c._beat_clock = lambda: read_at
        c.settings = c.session.settings = dreplace(c.settings, gateway_beat_tz=tz)
        g = c.bracket_group("SPYX")
        if fill_at is not None:
            g = {**g, "parent_fill": {**g["parent_fill"], "at": fill_at}}
        real = c.fills.exec_rows

        def rows(perm):
            got = [dict(r) for r in real(perm)]
            if rows_at is not None:
                got = [{**r, "received_at": rows_at} for r in got]
            return got + [{**got[0], "exec_id": f"x-{i}"} for i in range(extra_rows)]
        c.fills.exec_rows = rows
        if gen_execs != "keep":
            c._gen_execs = gen_execs(c)
        out.append(c._cohort_gap(g, c._gen_execs, aged=c._anchor_gap(g)[0]))   # Risk S1: resync's own, explicit
    _probe(rolled, after=go)
    return out[0]


def _proof(c, fills, gen=None):
    """Risk Q2 on d57e38f: an executions proof as _exec_proof builds it, from these fills as
    their raw request rows (this generation, completed now, no live execution since)."""
    rows = [bracket.raw_exec_row(1, f.contract, f.execution, n=i, live=False,
                                 gen=c.session.connection_generation) for i, f in enumerate(fills)]
    return {"gen": c.session.connection_generation if gen is None else gen, "mono": c._gen_execs["mono"],
            "start": c._gen_execs["start"], "seq": c._exec_seq, "rows": rows}


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_cohort_a_receipt_exactly_at_midnight_is_not_aged_out(rolled):
    now = _utc(2027, 1, 5, 14, 30)
    assert _cohort(rolled, now=now, rows_at="2027-01-04T23:59:59.999999+00:00",
                   fill_at="2027-01-04T23:59:59+00:00") is None
    assert "not older than the last midnight" in _cohort(rolled, now=now, rows_at="2027-01-05T00:00:00+00:00",
                                                         fill_at="2027-01-04T23:59:59+00:00")
    assert "not older than the last midnight" in _cohort(rolled, now=now, rows_at="2027-01-04T23:00:00+00:00",
                                                         fill_at="2027-01-05T00:00:00+00:00")


@pytest.mark.parametrize("day, offset_h", [((2027, 3, 14), 5), ((2027, 3, 15), 4), ((2027, 11, 7), 4),
                                           ((2027, 11, 8), 5)])
def test_cohort_dst_change_days_use_the_local_midnight(rolled, day, offset_h):
    """America/New_York: midnight is 05:00 UTC in EST and 04:00 UTC in EDT. 14 Mar 2027 (the
    spring change, at 02:00 local) starts in EST; 7 Nov 2027 (the fall change) starts in EDT."""
    tz = "America/New_York"
    now = _utc(*day, 14, 30)
    mid = _utc(*day, offset_h)
    before, at = (mid - timedelta(seconds=1)).isoformat(), mid.isoformat()
    assert _cohort(rolled, now=now, tz=tz, rows_at=before, fill_at=before) is None
    assert "not older" in _cohort(rolled, now=now, tz=tz, rows_at=at, fill_at=before)


def test_cohort_an_earlier_gateway_midnight_refuses(rolled):
    """The Gateway stopped serving the executions before our midnight (an earlier real
    midnight): the rows are absent but not older than our last midnight, so UNKNOWN."""
    now = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert "not older" in _cohort(rolled, now=now)


def test_cohort_a_request_that_completed_before_the_fills_proves_nothing_after_a_midnight(rolled):
    """Lead L2: a long-lived generation whose executions request completed BEFORE the fills
    (it returned none of them); a midnight later, the read's own clock would call them aged
    out. Judged at the request's completion instant: UNKNOWN."""
    done = _utc(2030, 1, 2, 14, 0)
    fills = _utc(2030, 1, 2, 15, 0).isoformat()
    assert "not older" in _cohort(rolled, now=done, rows_at=fills, fill_at=fills, read_at=_utc(2030, 1, 3, 14, 30))


def test_cohort_a_request_after_the_roll_still_holds_a_day_later_on_the_same_generation(rolled):
    done = _utc(2030, 1, 3, 14, 30)
    fills = _utc(2030, 1, 2, 15, 0).isoformat()
    assert _cohort(rolled, now=done, rows_at=fills, fill_at=fills, read_at=_utc(2030, 1, 4, 14, 30)) is None
    assert _cohort(rolled, now=done, rows_at=fills, fill_at=fills, read_at=None) is None     # the read's clock unused


def test_cohort_the_completion_instant_is_the_proven_clock_less_the_time_since(rolled):
    """The request's completion is stored as a monotonic reading at the resync; its instant
    is the proven beat clock now less the monotonic time elapsed since (None unproven)."""
    out = []

    def go(c):
        gen, mono = c._gen_execs["gen"], c._gen_execs["mono"]
        assert gen == c.session.connection_generation and type(mono) is float
        now = c._beat_clock()
        c.skip += 3600                                   # an hour of monotonic time passes
        c._beat_clock = lambda: now + timedelta(hours=1)
        out.append((now, c._execs_done_at(mono)))
        c._beat_clock = lambda: None
        out.append(c._execs_done_at(mono))
        out.append(c._execs_done_at(c.session._mono() + 5))        # a future reading: never
    _probe(rolled, after=go)
    (now, done), unproven, future = out
    assert now is not None and abs((done - now).total_seconds()) < 1.0
    assert unproven is None and future is None


def test_cohort_a_later_gateway_midnight_still_serves_the_rows_the_strict_path(tmp_path, monkeypatch, s2):
    """The Gateway still serves the executions (a later real midnight): all of the cohort is
    fresh and exactly the journal, PROTECTED by the in-window path with no clock needed."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    execs = list(w.ib.executions)
    assert execs
    _roll(w)
    w.ib.executions = execs
    _pin(w)
    assert _probe(w) == (Protection.PROTECTED, DETACHED)
    assert _cohort(w, now=None) is None                                  # all fresh: no clock read


def test_cohort_mixed_and_partial_and_unscoped_refuse(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    execs = list(w.ib.executions)
    _roll(w)
    w.ib.executions = execs
    _pin(w)
    now = _utc(2030, 1, 2, 14, 30)
    assert "only part" in _cohort(w, now=now, extra_rows=1)              # one of two fresh
    import copy as _copy

    def unscoped(c):
        f = _copy.deepcopy(execs[0])
        f.execution.acctNumber = ""
        return _proof(c, [f])
    assert "unscoped" in _cohort(w, now=now, gen_execs=unscoped)

    def foreign(c):
        f = _copy.deepcopy(execs[0])
        f.execution.execId = "foreign-1"
        return _proof(c, [*execs, f])
    assert "not a journalled parent fill" in _cohort(w, now=now, gen_execs=foreign)

    def sold(c):
        f = _copy.deepcopy(execs[0])
        f.execution.side = "SLD"
        return _proof(c, [f])
    assert "not a journalled parent fill" in _cohort(w, now=now, gen_execs=sold)


def _r1_case(execs, case):
    import copy as _copy
    f = _copy.deepcopy(execs[0])
    if case == "duplicate":
        return [*execs, f]                                   # the same broker row twice
    if case == "shares":
        f.execution.shares = float(f.execution.shares) + 1   # same execId, other shares
    elif case == "con_id":
        f.contract.conId = int(f.contract.conId) + 1         # same execId and perm, other contract
    elif case == "correction":
        f.execution.execId = f.execution.execId.rsplit(".", 1)[0] + ".99" if "." in f.execution.execId \
            else f.execution.execId + ".99"
        return [*execs, f]                                   # a correction of a fresh row
    elif case == "client":
        f.execution.clientId = int(f.execution.clientId) + 1
    elif case == "order_id":
        f.execution.orderId = int(f.execution.orderId) + 1
    elif case == "order_ref":
        f.execution.orderRef = "sa-other-1"
    return [f, *execs[1:]]


@pytest.mark.parametrize("case", ["duplicate", "shares", "con_id", "correction", "client", "order_id",
                                  "order_ref"])
def test_r1_each_fresh_row_is_exactly_its_journal_row(tmp_path, monkeypatch, s2, case):
    """Risk R1 on d57e38f: fresh rows are a list (a repeated broker row is never folded
    away), checked by the one helper re-arm uses (no correction, exactly the journalled
    permId, conId, shares, BOT, all-or-none) plus the journalled client id, api order id
    and orderRef. Any difference is UNKNOWN; the unchanged fresh set still passes."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    execs = list(w.ib.executions)
    _roll(w)
    w.ib.executions = execs
    _pin(w)
    now = _utc(2030, 1, 2, 14, 30)
    assert _cohort(w, now=now, gen_execs=lambda c: _proof(c, list(execs))) is None
    why = _cohort(w, now=now, gen_execs=lambda c: _proof(c, _r1_case(execs, case)))
    want = {"duplicate": "carries a correction", "correction": "carries a correction",
            "shares": "not a journalled parent fill", "con_id": "not a journalled parent fill",
            "client": "client id, order id or orderRef", "order_id": "client id, order id or orderRef",
            "order_ref": "client id, order id or orderRef"}[case]
    assert why is not None and want in why, why


def test_cohort_duplicated_journal_rows_refuse(rolled):
    from stock_agent.ibkr import client as cl
    out = []

    def go(c):
        real = c.fills.exec_rows
        c.fills.exec_rows = lambda perm: [dict(r) for r in real(perm)] * 2
        out.append(c._cohort_gap(c.bracket_group("SPYX"), c._gen_execs))   # Risk S1: resync's own, explicit
    _probe(rolled, after=go)
    assert "duplicated" in out[0] and cl is not None


@pytest.mark.parametrize("case", ["no_request", "old_generation", "clock_none", "tz_invalid", "tz_none", "naive",
                                  "malformed"])
def test_cohort_anything_unproven_refuses(rolled, case):
    now = _utc(2030, 1, 2, 14, 30)
    kw = {}
    if case == "no_request":
        kw["gen_execs"] = lambda c: None
    elif case == "old_generation":
        kw["gen_execs"] = lambda c: _proof(c, [], gen=c.session.connection_generation - 1)
    elif case == "clock_none":
        now = None
    elif case == "tz_invalid":
        kw["tz"] = "Not/AZone"
    elif case == "tz_none":
        kw["tz"] = None
    elif case == "naive":
        kw["rows_at"] = "2027-01-01T10:00:00"
    elif case == "malformed":
        kw["fill_at"] = "yesterday"
    why = _cohort(rolled, now=now, **kw)
    assert why is not None, case
    assert _cohort(rolled, now=_utc(2030, 1, 2, 14, 30)) is None         # the same host otherwise passes


# --- Security's seven spoofing / confusion cases (3) ---------------------------------------


def _lookalike(w, *, client_id, order_id, ref, replace_ours=False):
    import copy as _copy
    t = w.ib.add_foreign(symbol="SPYX", action="SELL", qty=1, aux=40.0, client_id=client_id, order_id=order_id,
                         ref=ref)
    t.contract = _copy.copy(w.stop.contract)
    if replace_ours:
        w.ib._trades = [x for x in w.ib._trades if x is not w.stop]
    return t


@pytest.mark.parametrize("replace_ours", [False, True])
def test_security_1_another_clients_lookalike_stop_is_refused(rolled, replace_ours):
    _lookalike(rolled, client_id=89, order_id=0 if replace_ours else 7, ref="sa-b-1-sl", replace_ours=replace_ours)
    assert _probe(rolled)[0] in (Protection.UNKNOWN, Protection.UNPROTECTED)


def test_security_2_a_replaced_stop_with_a_new_perm_is_refused_and_not_learned(rolled):
    new = rolled.stop_perm + 500
    for o in (rolled.stop.order, rolled.ib.wire_order(rolled.stop)):
        o.permId = new
    rolled.stop.orderStatus.permId = new
    _unknown(_probe(rolled))
    st = rolled.store()
    assert st.lookup("sa-b-1-sl").perm_id == rolled.stop_perm                # never overwritten
    st.close()


@pytest.mark.parametrize("ref, replace_ours", [("", False), ("sa-b-1-sl", False), ("sa-b-1-sl", True)])
def test_security_3_a_manual_tws_order_is_never_folded_in(rolled, ref, replace_ours):
    _lookalike(rolled, client_id=0, order_id=0, ref=ref, replace_ours=replace_ours)
    assert _probe(rolled)[0] in (Protection.UNKNOWN, Protection.UNPROTECTED)


def test_security_4a_two_processes_never_learn_a_perm_from_a_detached_row(rolled):
    """The orders row holds perm 0 before connect: process 1 reads the detached row and
    writes nothing; process 2 still sees perm 0 and reads UNKNOWN."""
    _sql(rolled, "UPDATE orders SET perm_id=0 WHERE client_order_id='sa-b-1-sl'")
    for _process in (1, 2):
        _unknown(_probe(rolled))
        st = rolled.store()
        assert st.lookup("sa-b-1-sl").perm_id == 0
        st.close()


def test_security_4b_a_perm_learned_earlier_in_the_same_process_is_refused(tmp_path, monkeypatch, s2):
    """perm 0 durable at start; the linked echo teaches it (allowed: parentId == the durable
    parent), then the roll in the same process: the detached proof refuses that perm."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _pin(w)
    _sql(w, "UPDATE orders SET perm_id=0 WHERE client_order_id='sa-b-1-sl'")
    c = w.factory(w.config)
    try:
        run(c.connect())
        assert c.orders.lookup("sa-b-1-sl").perm_id == w.stop_perm           # learned from the linked echo
        assert c._perm_written["sa-b-1-sl"] == "a later broker read or event"
        _roll(w, legacy=False)                     # D's linked provenance anchor stays (Risk Q3)
        _unknown(run(c._group_protection(c.bracket_group("SPYX"))), "recorded by this process")
    finally:
        run(c.aclose())
        c.orders.close()
        c.fills.close()
    # lead LR1: at the next start the linked anchor proves provenance only; the aged-out
    # cohort needs the reviewed clear's completed cohort (was PROTECTED on the linked anchor)
    _unknown(_probe(w), "an aged-out cohort needs the reviewed freeze clear's completed evidence")


@pytest.mark.parametrize("why", ["child", "child,trigger"])
def test_security_5_an_unactivated_child_is_refused(rolled, why):
    rolled.stop.orderStatus.whyHeld = why
    _unknown(_probe(rolled))


@pytest.mark.parametrize("case", ["sdk_parent_perm", "wire_parent_perm", "sdk_linked", "wire_linked"])
def test_security_7_mixed_links_or_another_parent_perm_are_refused(rolled, case):
    wire = rolled.ib.wire_order(rolled.stop)
    if case == "sdk_parent_perm":
        rolled.stop.order.parentPermId = 999
    elif case == "wire_parent_perm":
        wire.parentPermId = 999
    elif case == "sdk_linked":
        rolled.stop.order.parentId = rolled.g["parent_id"]           # the SDK record (and its status) link
    else:
        wire.parentId = rolled.g["parent_id"]                        # the raw openOrder row links
    _unknown(_probe(rolled))


def test_security_7_the_parent_fill_perm_as_parent_perm_is_accepted(rolled):
    perm = int(rolled.g["parent_fill"]["perm"])
    rolled.stop.order.parentPermId = perm
    rolled.ib.wire_order(rolled.stop).parentPermId = perm
    assert _probe(rolled) == (Protection.PROTECTED, DETACHED)


# --- (6) no pre-refusal OCA write, in either verb ------------------------------------------


@pytest.mark.parametrize("case", ["late_change", "sha", "fill_gap"])
@pytest.mark.parametrize("detached", [True, False])
def test_security_6_a_d_refusal_after_the_provisional_pin_leaves_oca_unset(tmp_path, monkeypatch, s2, case,
                                                                            detached):
    import hashlib
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    if detached:
        _roll(w)
    kw = {}
    if case == "late_change":                     # refused at the pre-commit re-check, after every check
        from stock_agent.ibkr.client import IbkrClient
        real, calls = IbkrClient.coherence, []

        def coherence(self):
            calls.append(1)
            got = real(self)
            return got if len(calls) == 1 else ("moved", got)
        monkeypatch.setattr(IbkrClient, "coherence", coherence)
    elif case == "sha":
        kw["sha"] = hashlib.sha256(b"other").hexdigest()
    else:
        _sql(w, "UPDATE bracket_groups SET parent_fill=NULL")
    before = snapshot(w)
    code, body = _cbf(w, *_ev(w, **({"freeze_sha256": kw["sha"]} if "sha" in kw else {})), pin=True, **kw)
    assert {"late_change": "changed during the clear", "sha": "the stored freeze is absent or its text changed",
            "fill_gap": "not reconciled"}[case] in body["error"]
    assert code == 1 and "clear-bracket-freeze" in body["error"]
    assert changed(before, snapshot(w)) == []
    assert _group(w)["oca_seen"] == ""
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w)) and _freeze_audit(w) == ([], None)
    _no_sends(w, s2)


@pytest.mark.parametrize("detached", [True, False])
def test_an_unpinned_group_rearm_refuses_then_d_pins_once_then_rearm_passes(tmp_path, monkeypatch, s2, detached):
    """Lead (31 Dec): one write path for the pin, inside D. Unpinned (the bracket freeze
    open): re-arm refuses naming the remedy and writes nothing; D pins once; re-arm passes."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    if detached:
        _roll(w)
    rb, _inv = _readback(w, tmp_path)
    before = snapshot(w)
    code, body = _cawh(w, rb)
    # Risk Q3 on d57e38f: a legacy detached stop has no provenance before D (unknown at the start reconcile)
    want = "not reconciled (a bracket's protection is unknown)" if detached else "not durably pinned: clear-bracket-freeze"
    assert code == 1 and want in body["error"], body
    assert changed(before, snapshot(w)) == [] and _group(w)["oca_seen"] == ""
    seen = []
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    real = SqliteOrderStore.bracket_set_oca

    def spy(self, ref, dig):
        seen.append(dig)
        return real(self, ref, dig)
    monkeypatch.setattr(SqliteOrderStore, "bracket_set_oca", spy)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 0, body
    assert seen == [w.digest] and _group(w)["oca_seen"] == w.digest         # pinned once, by D
    rb, _inv = _readback(w, tmp_path)
    code, body = _cawh(w, rb)
    assert code == 0 and body["result"]["state"] == wil.REARMED, body
    assert seen == [w.digest] and _rearm_audit(w) == ["rearmed"]           # re-arm wrote no pin
    _no_sends(w, s2)


@pytest.mark.parametrize("detached", [True, False])
def test_security_6_the_rearm_verb_never_pins(tmp_path, monkeypatch, s2, detached):
    """Re-arm consumes a durable pin only, linked or detached: unpinned, it refuses and
    writes nothing (it used to pin a linked stop's first echo). The bracket freeze is
    removed by hand here: the state where D has nothing to clear (reported to the lead)."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    if detached:
        _roll(w)
    frozen = wil.read_freezes(_fpath(w))
    frozen.pop("bracket_unprotected")              # the bracket freeze cleared by hand (the test's setup)
    wil.write_freezes(_fpath(w), frozen)
    rb, _inv = _readback(w, tmp_path)
    before = snapshot(w)
    code, body = _cawh(w, rb)
    want = ("not reconciled (a bracket's protection is unknown)" if detached   # Risk Q3: no provenance before D
            else "not durably pinned: clear-bracket-freeze with the independent readback")
    assert code == 1 and want in body["error"], body
    assert changed(before, snapshot(w)) == []
    assert _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def test_d_a_pin_that_does_not_read_back_stops_with_pin_failed_and_is_never_retried(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    monkeypatch.setattr(SqliteOrderStore, "bracket_set_oca", lambda self, ref, dig: None)     # a lost write
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "did not read back" in body["error"]
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["pin_failed"]
    assert _group(w)["oca_seen"] == "" and "bracket_unprotected" in wil.read_freezes(_fpath(w))
    monkeypatch.setattr(SqliteOrderStore, "bracket_set_oca", _REAL_SET_OCA)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "pin did not read back (needs review; never retried)" in body["error"]
    assert _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def _real_set_oca():
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    return SqliteOrderStore.bracket_set_oca


_REAL_SET_OCA = _real_set_oca()


def test_a_perm_from_this_processs_submit_acknowledgement_is_refused(rolled):
    """The sending process wrote the stop's permId at its acknowledgement (_note_ids): after
    a roll in that same process the detached proof refuses it, until a new process starts."""
    got = _probe(rolled, after=lambda c: c._note_ids("sa-b-1-sl", perm_id=rolled.stop_perm))
    _unknown(got, "recorded by this process (the submit acknowledgement)")


def test_l4_todays_behaviour_the_sending_process_reads_its_own_rolled_bracket_unknown(tmp_path, monkeypatch, s2):
    """Lead L4 (pins today's behaviour; the continuous-running question is with Risk and
    Security): the process that sent the bracket learned the stop's permId itself, so after
    the broker's roll its own sweep reads UNKNOWN ("recorded by this process"), freezes
    entries and pages; it sends, cancels and reserves nothing."""
    from tests.test_ibkr_equity import make
    from tests.test_ibkr_real_store_writes import World
    from tests.test_ibkr_stage2_bracket import _fill_parent, _pause_action, _send, pdt_ready
    from dataclasses import replace as dreplace
    from stock_agent import stage2_pause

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
        assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PROTECTED
        assert c._perm_written.get("sa-b-1-sl") is not None                 # this process wrote it
        w.stop = next(t for t in ib.trades() if t.order.orderRef == "sa-b-1-sl")
        w.config.IBKR_STAGE2_WITNESS_FILE = str(c.orders.s2_witness.path)
        _roll(w)
        placed, cancelled, reserved = len(ib.placed), len(ib.cancelled), len(s2.calls["reserve"])
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and "recorded by this process" in why and latched
        assert "bracket_unprotected" in c.session.entry_blocks
        assert (len(ib.placed), len(ib.cancelled), len(s2.calls["reserve"])) == (placed, cancelled, reserved)
        await c.aclose()
        c.orders.close()
        c.fills.close()
    run(go())


def test_l1_learn_perm_never_writes_a_stop_suffix_perm_without_a_group(rolled):
    """Lead L1 / Security 1a: a "-sl" ref with no bracket group row has no durable parent
    to compare, so no permId is learned for it."""
    from types import SimpleNamespace
    out = []

    def go(c):
        c.orders.record_intent("sa-x-9-sl", client_id=c.settings.client_id, submitted_at=c.now())
        rec = c.orders.lookup("sa-x-9-sl")
        trade = SimpleNamespace(order=SimpleNamespace(orderRef="sa-x-9-sl", permId=777, clientId=c.settings.client_id,
                                                      orderId=55, parentId=0),
                                orderStatus=SimpleNamespace(permId=777))
        c._learn_perm(trade)
        out.append((rec, c.orders.lookup("sa-x-9-sl"), dict(c._perm_written)))
    _probe(rolled, after=go)
    before, after, written = out[0]
    assert before is not None and before.perm_id == 0                   # an orders row, no group row
    assert after.perm_id == 0 and "sa-x-9-sl" not in written


def test_r3_a_second_orders_row_with_the_stop_perm_refuses(rolled):
    """Risk R3 on d57e38f: the orders_perm index is not unique; exactly one orders row
    (the stop's own ref) may carry the stop's permId. A first-match lookup returned the
    stop row here and passed."""
    _sql(rolled, "INSERT INTO orders (client_order_id, client_id, submitted_at, order_id, perm_id) "
                 "SELECT 'sa-z-9', client_id, submitted_at, order_id + 500, perm_id FROM orders "
                 "WHERE client_order_id='sa-b-1-sl'")
    st = rolled.store()
    try:
        assert st.by_perm_id(st.lookup("sa-b-1-sl").perm_id).client_order_id == "sa-b-1-sl"   # first match
        assert st.refs_with_perm(st.lookup("sa-b-1-sl").perm_id) == ["sa-b-1-sl", "sa-z-9"]
    finally:
        st.close()
    _unknown(_probe(rolled), "durable stop record does not match")


def _r4_mut(t, g, case):
    o = t.order
    if case == "stop_id":
        o.orderId = g["stop_id"] + 7
    elif case == "account":
        o.account = "SYNTH-OTHER"
    elif case == "con_id":
        t.contract.conId = g["con_id"] + 1
    elif case == "action":
        o.action = "BUY"
    elif case == "type":
        o.orderType = "LMT"
    elif case == "qty":
        o.totalQuantity = float(g["qty"]) + 1
    elif case == "aux":
        o.auxPrice = float(g["stop_price"]) + 0.01
    elif case == "perm_conflict":
        t.orderStatus.permId = int(o.permId) + 1
    elif case == "parent_perm":
        o.parentPermId = int(g["parent_perm"] or 9) + 1


@pytest.mark.parametrize("case", [None, "rec_order_id", "stop_id", "account", "con_id", "action", "type", "qty",
                                  "aux", "perm_conflict", "parent_perm"])
def test_r4_a_linked_looking_stop_callback_must_be_the_exact_stop(rolled, case):
    """Risk R4 on d57e38f: before _learn_perm writes a bracket stop's order id or permId,
    the callback must be the group's exact stop: the durable order id (if set), the group's
    stop_id, the pinned account, the group's contract, SELL STP at the group's quantity and
    stop price, one permId, no conflicting parent permId. Any mismatch writes nothing."""
    import copy as _copy
    _sql(rolled, "UPDATE orders SET perm_id=0 WHERE client_order_id='sa-b-1-sl'")
    if case == "rec_order_id":
        _sql(rolled, "UPDATE orders SET order_id=order_id+3 WHERE client_order_id='sa-b-1-sl'")
    out = []

    def go(c):
        g = c.bracket_group("SPYX")
        t = _copy.deepcopy(next(x for x in c.ib.trades() if x.order.orderRef == "sa-b-1-sl"))
        t.order.parentId = g["parent_id"]                            # linked-looking
        t.order.parentPermId = 0
        t.order.permId = t.orderStatus.permId = 424242
        t.order.account = str(c.account)
        _r4_mut(t, g, case)
        before = c.orders.lookup("sa-b-1-sl")
        c._learn_perm(t)
        after = c.orders.lookup("sa-b-1-sl")
        out.append((before.order_id, after.order_id, after.perm_id, "sa-b-1-sl" in c._perm_written))
    _probe(rolled, after=go)
    oid0, oid1, perm, tagged = out[0]
    if case is None:
        assert (oid1, perm, tagged) == (oid0, 424242, True)           # the exact stop is learned
    else:
        assert (oid1, perm, tagged) == (oid0, 0, False), case


@pytest.mark.parametrize("case", ["linked", "zeroed", "mixed"])
def test_r6_an_automatic_pin_needs_a_linked_stop_on_the_pin_read_itself(tmp_path, monkeypatch, s2, case):
    """Risk R6 on d57e38f: the sending process's automatic first pin (sent_here) checks the
    link on the very read it pins from: SDK record, every raw row and the received
    orderStatus all carry the durable parent. Zeroed or mixed between the ack and that read
    pins nothing (the group stays unpinned); linked pins as before."""
    from tests.test_ibkr_equity import make
    from tests.test_ibkr_real_store_writes import World
    from tests.test_ibkr_stage2_bracket import _fill_parent, _pause_action, _send, pdt_ready
    from dataclasses import replace as dreplace
    from stock_agent import stage2_pause
    from stock_agent.ibkr.client import IbkrClient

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
        stop = next(t for t in ib.trades() if t.order.orderRef == "sa-b-1-sl")
        if case in ("zeroed", "mixed"):
            ib.wire_order(stop).parentId = 0                                   # the broker's copy
            if case == "zeroed":
                stop.order.parentId = 0
        read = await c._bracket_read()
        why = c._first_pin(g, bracket.BracketGroup.from_row(g), read[0], sent_here=True)
        oca = c.bracket_group("SPYX")["oca_seen"]
        await c.aclose()
        c.orders.close()
        c.fills.close()
        return why, oca
    why, oca = run(go())
    if case == "linked":
        assert why is None and oca
    else:
        assert why is not None and oca == "", (why, oca)


def _pending(w, **extra):
    from tests.test_ibkr_real_store_writes import FREEZE_SHA
    wil._write(wil.freeze_audit_path(_fpath(w)), [{"key": "bracket_unprotected", "state": "clearing",
                                                  "freeze_sha256": FREEZE_SHA, "by": "operator", **extra}])


def _drop_freeze(w):
    frozen = wil.read_freezes(_fpath(w))
    frozen.pop("bracket_unprotected")
    wil.write_freezes(_fpath(w), frozen)


def test_item11_d_with_a_clean_audit_pins_once(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 0, body
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["cleared"] and _group(w)["oca_seen"] == w.digest
    _no_sends(w, s2)


def test_item11_d_with_a_pending_audit_and_the_freeze_present_pins_once(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    _pending(w)                                         # a crash before any pin (no "pin" in the record)
    before = _freeze_audit(w)
    code, body = _cbf(w, *_ev(w), pin=True)
    # Security S6 on 25c56c4 (was: retried and pinned once): any unfinished clear when
    # evidence is given is never retried (STOP: needs review); nothing changes
    assert code == 1 and "never retried" in body["error"] and "STOP" in body["error"], body
    assert _freeze_audit(w) == before and _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def test_item11_d_with_a_pending_audit_but_no_freeze_never_first_pins(tmp_path, monkeypatch, s2):
    """Risk F5: the pending-audit allowance for an absent freeze never admits a FIRST pin."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    _pending(w)
    _drop_freeze(w)
    before = _freeze_audit(w)
    code, body = _cbf(w, *_ev(w), pin=True)
    # Security S6 on 25c56c4: refused earlier now (an unfinished clear with evidence is never
    # retried); was: "a first OCA pin needs the stored freeze itself"
    assert code == 1 and "never retried" in body["error"], body
    assert _group(w)["oca_seen"] == "" and _freeze_audit(w) == before
    _no_sends(w, s2)


def test_s6_a_linked_d_without_evidence_retries_a_pending_audit_once(tmp_path, monkeypatch, s2):
    """Security S6 on 25c56c4 keeps the old allowance only without evidence: a pending
    (no pin, no evidence) record on a linked host is retried once and resolved."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _pending(w)
    code, body = _cbf(w, pin=True)
    assert code == 0, body
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["resolved", "cleared"]
    assert _group(w)["oca_seen"] == w.digest
    _no_sends(w, s2)


def test_s6_a_linked_d_with_a_pending_audit_but_no_freeze_never_first_pins(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _pending(w)
    _drop_freeze(w)
    before = _freeze_audit(w)
    code, body = _cbf(w, pin=True)
    assert code == 1 and "a first OCA pin needs the stored freeze itself" in body["error"], body
    assert _group(w)["oca_seen"] == "" and _freeze_audit(w) == before
    _no_sends(w, s2)


@pytest.mark.parametrize("extra", [{"evidence_sha256": "0" * 64}, {"cohort": {}}])
def test_s6_a_pending_legacy_evidence_clear_is_never_retried(tmp_path, monkeypatch, s2, extra):
    """Security S6: a pending record that carried evidence is never retried, with or without
    evidence now (a crashed D --evidence on an already-pinned stop included)."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _pending(w, **extra)
    before = _freeze_audit(w)
    code, body = _cbf(w, pin=True)
    assert code == 1 and "never retried" in body["error"] and "STOP" in body["error"], body
    assert _freeze_audit(w) == before and _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def test_item13_a_pending_clear_that_carried_a_pin_is_never_retried(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)
    _pending(w, pin=w.digest)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "never retried" in body["error"] and "STOP" in body["error"]
    assert _group(w)["oca_seen"] == ""
    _no_sends(w, s2)


def test_item12_13_an_identity_change_after_the_audit_stops_with_e_required(tmp_path, monkeypatch, s2):
    """Risk F5 / ruling 6: the final compare binds the full durable identity (here the
    parent's orders row moves during the pin); a post-audit failure is STOP / E_REQUIRED,
    never "nothing changed"; the audit and the pin are kept; a retry is refused."""
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    _roll(w)

    def moved(self, ref, dig):
        _REAL_SET_OCA(self, ref, dig)
        self._db.execute("UPDATE orders SET order_id=order_id+1 WHERE client_order_id='sa-b-1'")
    monkeypatch.setattr(SqliteOrderStore, "bracket_set_oca", moved)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "STOPPED after its audit record" in body["error"] and "E_REQUIRED" in body["error"]
    assert "nothing changed" not in body["error"]
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["stopped"]
    assert _group(w)["oca_seen"] == w.digest                                     # the pin is kept
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w))                  # the freeze is kept
    monkeypatch.setattr(SqliteOrderStore, "bracket_set_oca", _REAL_SET_OCA)
    code, body = _cbf(w, *_ev(w), pin=True)
    assert code == 1 and "never retried" in body["error"]
    _no_sends(w, s2)
