"""Stage 2 item 4 d, option B (lead ruling 28 Dec 2026): the operator's first-entry confirm
REQUEST, evaluated by the running bot. One test group per ruling condition. Synthetic."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as N

import pytest

from stock_agent.ibkr import first_confirm as fc
from stock_agent.ibkr import stage2_risk as r
from tests.test_ibkr_stage2_risk import DAY1, DAY2, FakeClient, _filled_first, _t, order, reserve
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture (the real-client test)
from tests.test_ibkr_stage2_risk import store  # noqa: F401 - the shared fixture

D = Decimal


@pytest.fixture
def prot():
    from stock_agent.ibkr.bracket import Protection
    return Protection


class Session:
    def __init__(self):
        self.entry_blocks: dict[str, str] = {}
        self.said: list[tuple] = []
        self.mode: str | None = None
        self.connection_generation = 1

    def _say(self, level, title, text, key):
        self.said.append((level, title, text, key))

    def write_mode_reason(self, *, risk_reducing):
        return self.mode


def _client(store, now, protection, **kw):  # noqa: F811
    c = FakeClient(store, now, protection=protection, **kw)
    c.session = Session()
    return c


def _paths(store):  # noqa: F811
    db = store._hw.with_name(store._hw.name.removesuffix(".hw"))
    req = fc.path_for_db(db)
    return db, req, req.with_name(req.name + ".result"), req.with_name(req.name + ".log")


def _req(store, now, ref="first", day=DAY1, by="lead"):  # noqa: F811
    return fc.request(_paths(store)[0], ref=ref, ny_day=day, by=by, now=now)


def _run(c):
    return asyncio.run(fc.process(c))


def _log(store):  # noqa: F811
    p = _paths(store)[3]
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


NOW = _t(DAY1, 10, 30)


# ------------------------------------------------------------------ condition 4: exit-0 text, read-only status


def test_the_request_says_not_discharged_and_status_is_read_only(store, prot):  # noqa: F811
    _filled_first(store)
    db, req, res, _ = _paths(store)
    got = _req(store, NOW)
    assert got["message"] == "REQUEST recorded, NOT discharged" == fc.MESSAGE
    assert got["ref"] == "first" and got["ny_day"] == "2026-12-29" and len(got["nonce"]) == 32
    assert got["result_path"] == str(res) and got["request_path"] == str(req)
    assert oct(req.stat().st_mode & 0o777) == "0o600"
    assert "not reconciled" in r.first_entry_block(_client(store, NOW, prot.PROTECTED))   # nothing discharged
    before = sorted(p.name for p in db.parent.iterdir())
    st = fc.status(db)
    assert st["pending"]["nonce"] == got["nonce"] and st["result"] is None and st["discharged"] is False
    assert sorted(p.name for p in db.parent.iterdir()) == before                          # read-only
    assert store.s2_confirms() == []


def test_a_pending_request_refuses_a_second_one_until_it_expires(store):  # noqa: F811
    _filled_first(store)
    first = _req(store, NOW)
    with pytest.raises(fc.Pending):
        _req(store, NOW + timedelta(minutes=5))
    again = _req(store, NOW + timedelta(minutes=31))                    # the expired one is replaced
    assert again["nonce"] != first["nonce"]
    assert [x["event"] for x in _log(store)] == ["request", "replaced", "request"]


@pytest.mark.parametrize("kw, match", [({"ref": "bad ref"}, "--ref"), ({"day": DAY2}, "not today's"),
                                       ({"ref": "x" * 65}, "--ref")])
def test_request_usage_errors_write_nothing(store, kw, match):  # noqa: F811
    with pytest.raises(ValueError, match=match):
        _req(store, NOW, **kw)
    assert not _paths(store)[1].exists()


def test_no_request_after_the_close(store):  # noqa: F811
    with pytest.raises(ValueError, match="no open session"):
        _req(store, _t(DAY1, 16, 1))


# ------------------------------------------------------------------ pass: one row, file, log line, alert; consumed


def test_a_valid_request_discharges_once_with_full_audit(store, prot):  # noqa: F811
    _filled_first(store)
    db, req, res, _ = _paths(store)
    nonce = _req(store, NOW)["nonce"]
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    got = _run(c)
    assert got["outcome"] == "discharged" and got["nonce"] == nonce
    assert r.first_entry_block(c) is None
    assert not req.exists()                                             # consumed
    assert json.loads(res.read_text())["outcome"] == "discharged"
    rows = store.s2_confirms()
    assert len(rows) == 1 and rows[0]["outcome"] == "discharged" and rows[0]["by"] == "lead"
    assert [x["event"] for x in _log(store)] == ["request", "result"]
    assert len(c.session.said) == 1 and c.session.said[0][3] == f"first-confirm:{nonce[:8]}:discharged"
    st = fc.status(db)
    assert st["discharged"] is True and st["result"]["nonce"] == nonce and st["pending"] is None
    assert _run(c) is None                                              # nothing left to do
    reserve(store, order("second", 1250, symbol="BBB", at=_t(DAY1, 10, 40)))      # step-1 caps from here


def test_the_gate_evaluates_a_waiting_request_on_its_settle_call(store, prot):  # noqa: F811
    _filled_first(store)
    _req(store, NOW)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    assert asyncio.run(r.settle_first_entry(c)) is False                # the gate itself never discharges
    assert r.first_entry_block(c) is None                               # the operator's request did
    assert fc.status(_paths(store)[0])["discharged"] is True


# ------------------------------------------------------------------ condition 3: consumed on refusal; a new request needed


@pytest.mark.parametrize("state", ["UNPROTECTED", "UNKNOWN", "PENDING", "CLOSED"])
def test_a_refusal_consumes_the_request_and_a_new_one_is_needed(store, prot, state):  # noqa: F811
    _filled_first(store)
    db, req, res, _ = _paths(store)
    n1 = _req(store, NOW)["nonce"]
    c = _client(store, NOW + timedelta(minutes=1), getattr(prot, state))
    got = _run(c)
    assert got["outcome"] == "refused" and "protective stop is" in got["reason"]
    assert not req.exists() and json.loads(res.read_text())["reason"] == got["reason"]
    assert c.session.said[0][0] == "critical" and "refused" in c.session.said[0][2]
    assert "not reconciled" in r.first_entry_block(c)
    c._protection = prot.PROTECTED
    assert _run(c) is None                                              # no late pass from the refused one
    assert "not reconciled" in r.first_entry_block(c)
    n2 = _req(store, NOW + timedelta(minutes=2))["nonce"]
    assert _run(c)["outcome"] == "discharged" and n2 != n1
    assert [x["outcome"] for x in store.s2_confirms()] == ["refused", "discharged"]


def test_an_unsettled_or_partial_first_entry_is_refused(store, prot):  # noqa: F811
    from tests.test_ibkr_stage2_risk import baseline
    baseline(store)
    reserve(store, order("first", 400))
    _req(store, NOW)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    assert "not settled" in _run(c)["reason"]
    store.s2_release("first", {"status": "Cancelled", "filled_qty": D(4), "filled_all_in": D("159.3"),
                               "executions_reconciled": True}, at=_t(DAY1, 10, 31))
    _req(store, NOW + timedelta(minutes=2))
    assert "exact quantity" in _run(c)["reason"]
    assert "not reconciled" in r.first_entry_block(c)


# ------------------------------------------------------------------ condition 1: exact ref and day


def test_another_ref_is_refused_and_consumed(store, prot):  # noqa: F811
    _filled_first(store)
    _req(store, NOW, ref="not-first")
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    got = _run(c)
    assert got["outcome"] == "refused" and "not the pending first entry" in got["reason"]
    assert not _paths(store)[1].exists() and "not reconciled" in r.first_entry_block(c)


def test_a_request_for_another_day_is_void(store, prot):  # noqa: F811
    _filled_first(store)
    _req(store, NOW)
    c = _client(store, _t(DAY2, 9, 31), prot.PROTECTED)                 # read next day (expired as well)
    assert _run(c)["outcome"] == "void"
    assert "not reconciled" in r.first_entry_block(c)


# ------------------------------------------------------------------ condition 2: 30 minutes or the close


def test_unused_after_thirty_minutes_is_void(store, prot):  # noqa: F811
    _filled_first(store)
    _req(store, NOW)
    c = _client(store, NOW + timedelta(minutes=30), prot.PROTECTED)
    got = _run(c)
    assert got["outcome"] == "void" and "expired" in got["reason"]
    assert "not reconciled" in r.first_entry_block(c) and not _paths(store)[1].exists()


def test_the_close_comes_first(store, prot):  # noqa: F811
    _filled_first(store)
    got = _req(store, _t(DAY1, 15, 50))
    assert got["expires_at"] == _t(DAY1, 16).isoformat()
    c = _client(store, _t(DAY1, 16, 0, 1), prot.PROTECTED)
    assert _run(c)["outcome"] == "void"
    assert "not reconciled" in r.first_entry_block(c)


# ------------------------------------------------------------------ condition 5: malformed / duplicate / foreign = ignored


def _raw(store, body, mode=0o600):  # noqa: F811
    req = _paths(store)[1]
    req.write_text(body if isinstance(body, str) else json.dumps(body))
    os.chmod(req, mode)
    return req


def _good(**over):
    at = NOW
    rec = {"v": 1, "ref": "first", "ny_day": "2026-12-29", "nonce": "a" * 32, "by": "lead", "at": at.isoformat(),
           "expires_at": (at + timedelta(minutes=30)).isoformat()}
    rec.update(over)
    return rec


@pytest.mark.parametrize("body, mode, why", [
    ("{not json", 0o600, "malformed"),
    (json.dumps(_good(extra=1)), 0o600, "fields"),
    (json.dumps(_good(nonce="xyz")), 0o600, "nonce"),
    (json.dumps(_good(expires_at=(NOW + timedelta(hours=2)).isoformat())), 0o600, "times"),
    (json.dumps(_good()) + " " * 3000, 0o600, "oversized"),
    (json.dumps(_good()), 0o644, "group or world"),
])
def test_a_bad_request_file_is_ignored_alerted_and_never_discharges(store, prot, body, mode, why):  # noqa: F811
    _filled_first(store)
    req = _raw(store, body, mode)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    got = _run(c)
    assert got["outcome"] == "ignored" and why in got["reason"]
    assert not req.exists() and c.session.said[0][0] == "critical"
    assert "not reconciled" in r.first_entry_block(c) and store.s2_confirms() == []


def test_a_symlinked_request_is_ignored(store, prot, tmp_path):  # noqa: F811
    _filled_first(store)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(_good()))
    os.chmod(target, 0o600)
    req = _paths(store)[1]
    req.symlink_to(target)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    got = _run(c)
    assert got["outcome"] == "ignored" and "not a regular file" in got["reason"]
    assert target.exists() and "not reconciled" in r.first_entry_block(c)


def test_a_replayed_nonce_is_ignored_as_a_duplicate(store, prot):  # noqa: F811
    _filled_first(store)
    _raw(store, _good())
    c = _client(store, NOW + timedelta(minutes=1), prot.UNPROTECTED)
    assert _run(c)["outcome"] == "refused"
    _raw(store, _good())                                                # the same nonce again
    c._protection = prot.PROTECTED
    got = _run(c)
    assert got["outcome"] == "ignored" and "duplicate" in got["reason"]
    assert "not reconciled" in r.first_entry_block(c)
    assert [x["outcome"] for x in store.s2_confirms()] == ["refused"]   # one row per nonce


def test_a_crash_after_the_claim_never_evaluates_twice(store, prot, monkeypatch):  # noqa: F811
    _filled_first(store)
    _req(store, NOW)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)

    async def crash(*a, **k):
        raise SystemExit("crash mid-evaluation")
    monkeypatch.setattr(r, "confirm_first_entry", crash)
    with pytest.raises(SystemExit):
        _run(c)
    monkeypatch.undo()
    got = _run(c)                                                       # the restarted bot reads it again
    assert got["outcome"] == "ignored" and "duplicate" in got["reason"]
    assert "not reconciled" in r.first_entry_block(c)


def test_a_future_dated_request_is_ignored(store, prot):  # noqa: F811
    _filled_first(store)
    at = NOW + timedelta(minutes=10)
    _raw(store, _good(at=at.isoformat(), expires_at=(at + timedelta(minutes=30)).isoformat()))
    c = _client(store, NOW, prot.PROTECTED)
    assert _run(c)["outcome"] == "ignored"
    assert "not reconciled" in r.first_entry_block(c)


def test_process_never_raises_and_an_in_memory_store_is_a_no_op(prot):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    mem = SqliteOrderStore(":memory:")
    try:
        assert _run(_client(mem, NOW, prot.PROTECTED)) is None
    finally:
        mem.close()
    assert _run(N(orders=None)) is None


# ------------------------------------------------------------------ condition 6: hold / latch / freeze at evaluation = refusal


def _hold(store, c, kind):  # noqa: F811
    from stock_agent.ibkr import entry_lock
    from stock_agent.ibkr import write_interlock as wil
    if kind == "entry lock":
        entry_lock.lock(entry_lock.lock_path(store), by="lead", reason_text="synthetic")
    elif kind == "hold-all-writes":
        wil.hold_all_writes(wil.interlock_path(store), by="lead", reason="synthetic")
    elif kind == "durable freeze":
        wil.write_freezes(wil.freeze_path(store), {"synthetic": "freeze"})
    elif kind == "reconcile freeze":
        c._frozen = "synthetic freeze"
    elif kind == "entry block":
        c.session.entry_blocks["account_proof"] = "synthetic"
    elif kind == "write mode":
        c.session.mode = "synthetic gate"
    elif kind == "latch":
        store.close()                                                   # an unreadable latch is a trip


@pytest.mark.parametrize("kind", ["entry lock", "hold-all-writes", "durable freeze", "reconcile freeze",
                                  "entry block", "write mode"])
def test_a_hold_at_evaluation_is_a_refusal(store, prot, kind):  # noqa: F811
    _filled_first(store)
    _req(store, NOW)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    _hold(store, c, kind)
    got = _run(c)
    assert got["outcome"] == "refused", got
    assert "not reconciled" in r.first_entry_block(c) and not _paths(store)[1].exists()


def test_a_tripped_loss_latch_at_evaluation_is_a_refusal(store, prot, monkeypatch):  # noqa: F811
    _filled_first(store)
    _req(store, NOW)
    c = _client(store, NOW + timedelta(minutes=1), prot.PROTECTED)
    monkeypatch.setattr(r, "loss_latch_reason", lambda client: "daily loss latch tripped (synthetic)")
    got = _run(c)
    assert got["outcome"] == "refused" and "latch tripped" in got["reason"]
    monkeypatch.undo()
    assert "not reconciled" in r.first_entry_block(c)


# ------------------------------------------------------------------ condition 5: writing the request needs no broker


def test_the_verb_needs_no_broker_and_no_agent_lock(store, monkeypatch, capsys):  # noqa: F811
    import socket

    from stock_agent import ibkr_operator as op

    def no_net(*a, **k):
        raise AssertionError("the request touched the network")
    monkeypatch.setattr(socket, "create_connection", no_net)
    monkeypatch.setattr(socket.socket, "connect", no_net)
    db = _paths(store)[0]
    monkeypatch.setattr(op, "ORDER_DB", db.name)
    monkeypatch.setattr(fc, "ny_day_of", lambda at: DAY1)
    monkeypatch.setattr(fc, "expiry", lambda at, day: at + timedelta(minutes=30))
    args = N(action="confirm-first-entry", ref="first", ny_day="2026-12-29")
    assert op._first_confirm_verb(args, db.parent, "lead", None, __import__("sys").stdout) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["message"] == "REQUEST recorded, NOT discharged"
    assert out["result_path"].endswith(".first-entry-confirm.result")
    assert op._first_confirm_verb(args, db.parent, "lead", None, __import__("sys").stdout) == 1   # pending
    capsys.readouterr()
    st = N(action="first-entry-status")
    assert op._first_confirm_verb(st, db.parent, "lead", None, __import__("sys").stdout) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["discharged"] is False and got["pending"]["ref"] == "first"
    bad = N(action="confirm-first-entry", ref="first", ny_day="not-a-day")
    assert op._first_confirm_verb(bad, db.parent, "lead", None, __import__("sys").stdout) == 2
    assert op._first_confirm_verb(args, db.parent / "nowhere", "lead", None, __import__("sys").stdout) == 3


def test_the_verb_parses_and_bypasses_the_agent_lock():
    from stock_agent import ibkr_operator as op
    a = op._parser().parse_args(["--by", "lead", "confirm-first-entry", "--ref", "first", "--ny-day", "2026-12-29"])
    assert (a.action, a.ref, a.ny_day) == ("confirm-first-entry", "first", "2026-12-29")
    assert op._parser().parse_args(["--by", "lead", "first-entry-status"]).action == "first-entry-status"


# ------------------------------------------------------------------ the real client, after the nightly restart


def _shim_evidence(c, monkeypatch):
    """TEST SHIM until the integration owner's client.bracket_evidence lands: the same
    shape from his current read (one _bracket_read, his _group_protection)."""
    async def bracket_evidence(ref):
        g = next((g for g in c.orders.bracket_groups() if g["ref"] == ref), None)
        if g is None:
            return None
        gen = c.session.connection_generation
        read = await c._bracket_read()
        p, why = await c._group_protection(g, require_oca_echo=True, read=read)
        trades, pos = read
        stop = next((t for t in trades if int(t.order.orderId) == g["stop_id"]), None)
        rem = (D(str(stop.order.totalQuantity)) - D(str(stop.orderStatus.filled or 0))) if stop else None
        return {"state": p, "why": why, "ref": ref, "symbol": g["symbol"], "con_id": g["con_id"],
                "parent_id": g["parent_id"], "parent_perm": g["parent_perm"], "stop_id": g["stop_id"],
                "stop_perm": g["stop_perm"], "stop_remaining": rem, "position": pos.get(g["con_id"], D(0)),
                "generation": gen}
    monkeypatch.setattr(c, "bracket_evidence", bracket_evidence, raising=False)


@pytest.mark.parametrize("hold", [False, True])
def test_the_real_client_discharges_after_a_restart_on_the_next_proven_refresh(tmp_path, monkeypatch, hold):
    """Item 2's restart case (8eef8bf), real modules: the first entry filled in an earlier
    session (parent gone, fee unknown) converts once and reads PROTECTED. A request is
    evaluated on the next proven account refresh (observe, after the permit is issued), so
    the post-fill settle block ("account_proof") has cleared by then; while it is set, the
    request is refused like any other hold."""
    from pathlib import Path

    import tests.ibkr_mini_fake as f
    from stock_agent.ibkr.bracket import Protection
    from tests.test_ibkr_stage2_bracket import _filled_then_restarted
    from tests.test_ibkr_equity import run

    monkeypatch.setattr(f, "NOW", _t(DAY1, 9, 35).replace(year=2026, month=11, day=24))

    async def go():
        ib, c = await _filled_then_restarted(tmp_path, monkeypatch, fee=False, real=True)
        if not hasattr(c, "bracket_evidence"):
            _shim_evidence(c, monkeypatch)
        p, why, _latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED, why
        db = Path(str(c.orders._hw).removesuffix(".hw"))
        day = fc.ny_day_of(c.now())
        assert "account_proof" in c.session.entry_blocks       # a capital event since the last refresh
        fc.request(db, ref="sa-b-1", ny_day=day, by="lead", now=c.now())
        got = await fc.process(c)                    # e.g. the gate's settle call, right now
        assert got["outcome"] == "refused" and "account_proof" in got["reason"]
        assert "not reconciled" in r.first_entry_block(c)
        fc.request(db, ref="sa-b-1", ny_day=day, by="lead", now=c.now())
        if c._last_capital_cb is not None:           # the post-fill settle delay has passed
            c._last_capital_cb -= 30
        if hold:                                     # hold-all-writes while the bot runs
            from stock_agent.ibkr import write_interlock as wil
            wil.hold_all_writes(wil.interlock_path(c.orders), by="lead", reason="synthetic")
        await c.get_account()                        # proven refresh -> observe -> the request
        if hold:
            await r.settle_first_entry(c)            # or the gate: either way it is evaluated now
            st = fc.status(db)
            assert st["result"]["outcome"] == "refused" and st["pending"] is None, st["result"]
            assert "not reconciled" in r.first_entry_block(c)
            await c.aclose()
            return
        st = fc.status(db)
        assert st["discharged"] is True, (st["result"]["outcome"], st["result"]["reason"])
        assert r.first_entry_block(c) is None
        (row,) = [x for x in c.orders.s2_confirms() if x["outcome"] == "discharged"]
        assert row["ref"] == "sa-b-1" and row["by"] == "lead"
        await c.aclose()
    run(go())
