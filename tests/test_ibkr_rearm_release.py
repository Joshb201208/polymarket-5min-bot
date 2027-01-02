"""Risk on b3ed837 (5): the attended, expiring, single-use release of "rearm_admission"
only, bound to the epoch, the RUNNING record and its process, with an explicit owner
authorization and fresh proofs. Synthetic fixtures only (no real ids or accounts).

The permit / Stage 2 snapshot / loss / PDT inputs are stand-ins here (each is proven by
its own suite); these tests pin what the release requires of them and what it lifts."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from stock_agent.ibkr import rearm_release as rr
from stock_agent.ibkr import stage2_risk as real_s2
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_rearm import _held, _rearm, _restart
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401

NOW = datetime(2026, 12, 30, 15, 30, tzinfo=timezone.utc)          # 10:30 New York, a session day
DAY = NOW.date()


def _s2mod():
    """The Stage 2 module the client imports (the s2 fixture installs a stand-in)."""
    import stock_agent.ibkr as pkg
    return pkg.stage2_risk


async def _running(tmp_path, monkeypatch, *, proofs=True, first=True):
    """RUNNING after a re-arm, rearm_admission set, the first entry discharged."""
    ib, c, path = await _held(tmp_path, monkeypatch)
    stage2_risk = _s2mod()
    await _rearm(c, path)
    _restart(c)
    await c._on_reconciled_admission(c.session.connection_generation)
    assert wil.read_record(path)[0]["state"] == wil.RUNNING and "rearm_admission" in c.session.entry_blocks
    clock = [NOW + timedelta(minutes=1)]
    monkeypatch.setattr(c, "now", lambda: clock[0])
    monkeypatch.setattr(stage2_risk, "first_entry_block", lambda client: None)
    if first:
        _first(c, monkeypatch)
    if proofs:
        async def account():
            c.session.permit = _permit(c)
        monkeypatch.setattr(c, "get_account", account)

        async def snap(client):
            return real_s2.Snapshot(at=NOW, equity=None, settled_usd=None, gross_long=None)
        monkeypatch.setattr(stage2_risk, "snapshot", snap)
        monkeypatch.setattr(stage2_risk, "loss_latch_reason", lambda client: None)
    return ib, c, path, clock


FIRST = "sa-b-1"                               # the original first entry (the fixture's bracket)


def _permit(c, ttl=60.0):
    """A permit as a verified refresh issues it (this generation and incarnation, unexpired)."""
    from decimal import Decimal

    from stock_agent.ibkr.entry_permit import EntryPermit
    s = c.session
    t = float(s._mono())
    return EntryPermit(generation=s.connection_generation, incarnation=s.incarnation(), regime="cash",
                       funds=Decimal(1000), issued=t, expires=t + ttl)


def _first(c, monkeypatch, **over):
    """R2 (d): the original first reservation (before the re-arm), settled, with its attributed
    durable evidence, one first_settled row and its claimed confirm request (synthetic)."""
    issued = datetime.fromisoformat(c._rearm_issued_at)
    ev = {"by": "operator", "status": "Filled", "filled_qty": "1", "filled_all_in": "50", "protection": "protected",
          "symbol": "SPYX", "con_id": "1340", "parent_id": "1", "stop_id": "3", "stop_perm": "9", "stop_remaining": "1",
          "position": "1", "generation": "1", "nonce": "c" * 32}
    res = {"ref": FIRST, "symbol": "SPYX", "con_id": 1340, "qty": "1", "cost": "50", "ny_day": DAY.isoformat(),
           "at": (issued - timedelta(hours=1)).isoformat(), "first": 1, "status": "Filled", "filled_qty": "1",
           "filled_all_in": "50", "released_at": (issued - timedelta(minutes=30)).isoformat()}
    rec = {"ref": FIRST, "cost": "50", "at": res["at"], "settled_at": issued.isoformat(), "evidence": ev,
           "settled_log": [{"detail": dict(ev), "at": issued.isoformat()}],
           "confirms": [{"nonce": ev["nonce"], "by": "operator", "claimed_at": issued.isoformat(), "outcome": None}]}
    res.update(over.pop("res", {}))
    rec.update(over)
    monkeypatch.setattr(c.orders, "s2_first", lambda: {k: rec[k] for k in ("ref", "cost", "at", "settled_at")})
    monkeypatch.setattr(c.orders, "s2_first_record", lambda: rec)
    real = c.orders.s2_reservation
    monkeypatch.setattr(c.orders, "s2_reservation", lambda ref: dict(res) if ref == FIRST else real(ref))
    return rec, res


def _db(path: Path) -> Path:
    return Path(str(path).removesuffix(".write-interlock"))


def _request(path, **kw):
    args = dict(ny_day=DAY, by="operator", owner_authorization="owner approves the release (test)", now=NOW,
                session_until=NOW + timedelta(hours=2), first_ref=FIRST)
    args.update(kw)
    return rr.request(_db(path), **args)


def _log(path):
    p = Path(str(rr.path_for_db(_db(path))) + ".log")
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_the_release_lifts_rearm_admission_only(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        c.session.block_entries("bracket_echo", "an unrelated block (test)", "t", "t")
        n = len(ib.placed)
        got = _request(path)
        assert got["message"] == rr.MESSAGE and "NOT released" in got["message"]
        res = await rr.process(c)
        assert res["outcome"] == "released", res
        assert "rearm_admission" not in c.session.entry_blocks and "bracket_echo" in c.session.entry_blocks
        assert not rr.path_for_db(_db(path)).exists()                   # consumed
        assert rr.status(_db(path))["released"] is True
        assert any(r.get("owner_authorization") for r in _log(path) if r.get("event") == "result")
        assert len(ib.placed) == n and wil.read_record(path)[0]["state"] == wil.RUNNING
        await c.aclose()
    run(go())


WHY = {"permit": "no entry permit", "gaps": "snapshot has gaps", "loss": "loss latch", "pdt": "PDT evidence",
       "inventory": "inventory changed since the re-arm", "first_entry": "not discharged",
       "record": "another RUNNING record", "process": "another process", "expired_during": "expired during",
       "no_block": "no rearm_admission block"}


@pytest.mark.parametrize("case", ["permit", "gaps", "loss", "pdt", "inventory", "first_entry", "record",
                                  "process", "expired_during", "no_block"])
def test_the_release_refuses_and_the_block_stays(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, path, clock = await _running(tmp_path, monkeypatch)
        stage2_risk = _s2mod()
        _request(path)
        if case == "permit":
            async def account():
                c.session.permit = None
            monkeypatch.setattr(c, "get_account", account)
        elif case == "gaps":
            async def snap(client):
                return real_s2.Snapshot(at=NOW, equity=None, settled_usd=None, gross_long=None,
                                            gaps=("a gap (test)",))
            monkeypatch.setattr(stage2_risk, "snapshot", snap)
        elif case == "loss":
            monkeypatch.setattr(stage2_risk, "loss_latch_reason", lambda client: "the loss latch tripped (test)")
        elif case == "pdt":
            from stock_agent.ibkr import pdt_gate

            async def snap(client):
                return real_s2.Snapshot(at=NOW, equity=None, settled_usd=None, gross_long=None, live=True)
            monkeypatch.setattr(stage2_risk, "snapshot", snap)
            monkeypatch.setattr(pdt_gate, "check", lambda db, day, pdt: "PDT evidence is unknown (test)")
        elif case == "inventory":
            monkeypatch.setattr(wil, "rearm_digest", lambda inv: "rearm:changed")
        elif case == "first_entry":
            monkeypatch.setattr(stage2_risk, "first_entry_block", lambda client: "not discharged (test)")
        elif case == "record":
            c._interlock_nonce = "another"                         # a later CAS / restart
        elif case == "process":
            monkeypatch.setattr(wil, "owner_id", lambda pid=None: {"boot": "other", "start": 1})
        elif case == "expired_during":
            async def account():
                clock[0] = NOW + timedelta(hours=2)
                c.session.permit = _permit(c)
            monkeypatch.setattr(c, "get_account", account)
        elif case == "no_block":
            c.session.unblock_entries("rearm_admission")
        res = await rr.process(c)
        assert res["outcome"] == "refused", res
        assert WHY[case] in res["reason"], res["reason"]
        if case != "no_block":
            assert "rearm_admission" in c.session.entry_blocks
        assert not rr.path_for_db(_db(path)).exists()                   # consumed: a new request is needed
        await c.aclose()
    run(go())


def test_a_request_is_single_use_and_a_crash_after_the_claim_never_re_evaluates(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        _request(path)
        req = rr.path_for_db(_db(path))
        body = req.read_bytes()
        rec, _ = rr.read_request(req)
        assert rr.claim(c.orders, rec["nonce"], NOW)                   # the claim landed, then a crash
        res = await rr.process(c)
        assert res["outcome"] == "ignored" and "rearm_admission" in c.session.entry_blocks
        req.write_bytes(body)
        req.chmod(0o600)
        assert (await rr.process(c))["outcome"] == "ignored"            # a replayed file: never again
        assert "rearm_admission" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_an_expired_request_is_void(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, clock = await _running(tmp_path, monkeypatch)
        _request(path)
        clock[0] = NOW + rr.TTL + timedelta(seconds=1)
        assert (await rr.process(c))["outcome"] == "void"
        assert "rearm_admission" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_the_verb_needs_owner_authorization_and_a_re_proved_running_record(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="not a RUNNING record"):     # HELD: nothing to release
            _request(path)
        await _rearm(c, path)
        with pytest.raises(ValueError, match="not a RUNNING record"):     # REARMED: not re-proved yet
            _request(path)
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        with pytest.raises(ValueError, match="owner-authorization"):
            _request(path, owner_authorization="   ")
        _request(path)
        with pytest.raises(rr.Pending):
            _request(path)
        assert "rearm_admission" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_the_operator_verbs_are_offline_and_parse():
    from stock_agent import ibkr_operator as op
    p = op._parser()
    a = p.parse_args(["--by", "operator", "release-rearm-admission", "--owner-authorization", "ok (test)",
                      "--ny-day", "2026-12-30", "--session-until", "12:00", "--first-ref", FIRST,
                      "--scope", "rearm_admission"])
    assert a.action == "release-rearm-admission" and a.scope == "rearm_admission"
    with pytest.raises(SystemExit):
        p.parse_args(["--by", "operator", "release-rearm-admission", "--owner-authorization", "ok (test)",
                      "--ny-day", "2026-12-30"])                          # no session / scope: refused
    with pytest.raises(SystemExit):
        p.parse_args(["--by", "operator", "release-rearm-admission", "--ny-day", "2026-12-30"])
    assert "release-rearm-admission" not in op.CONNECTING


# --- Risk on c30a336 (R2): session/scope, armed generation, commit-time permit and PDT,
# the original reservation and its attributed settlement ------------------------------------

R2_WHY = {"outside_session": "outside the authorized session", "scope_origin": "not rearm_admission of this re-arm",
          "first_ref": "another first entry", "armed_gen": "not the one the re-arm re-proof armed",
          "permit_expiry": "permit is no longer valid", "pdt_at_commit": "PDT at commit",
          "reservation_after": "not the original one", "evidence_mismatch": "does not match the original",
          "unattributed": "not attributed", "audit_twice": "exactly once", "not_settled": "not durably settled",
          "inventory": "does not hold the original first entry", "not_first": "original reservation is missing"}


@pytest.mark.parametrize("case", sorted(R2_WHY))
def test_r2_the_release_refuses_at_its_binding_and_at_commit(tmp_path, monkeypatch, s2, case):
    from stock_agent.broker import BrokerError

    async def go():
        ib, c, path, clock = await _running(tmp_path, monkeypatch)
        stage2_risk = _s2mod()
        _request(path)
        req = rr.read_request(rr.path_for_db(_db(path)))[0]
        deadline = datetime.fromisoformat(req["expires_at"])
        if case == "outside_session":
            req["session"] = {**req["session"], "until": (clock[0] - timedelta(seconds=1)).isoformat()}
        elif case == "scope_origin":
            req["scope"] = {**req["scope"], "rearm_origin": "another"}
        elif case == "first_ref":
            req["scope"] = {**req["scope"], "first_ref": "sa-b-other"}
        elif case == "armed_gen":
            c._armed_gen = c.session.connection_generation - 1
        elif case == "permit_expiry":
            async def account():
                c.session.permit = _permit(c, ttl=-1.0)          # issued, already past its expiry
            monkeypatch.setattr(c, "get_account", account)
        elif case == "pdt_at_commit":
            from stock_agent.ibkr import pdt_gate

            async def snap(client):
                return real_s2.Snapshot(at=NOW, equity=None, settled_usd=None, gross_long=None, live=True)
            monkeypatch.setattr(stage2_risk, "snapshot", snap)
            monkeypatch.setattr(stage2_risk, "_ny_day_now", lambda client: DAY, raising=False)
            calls = []
            monkeypatch.setattr(pdt_gate, "check", lambda db, day, pdt: (
                calls.append(1), None if len(calls) == 1 else "PDT at commit (test)")[1])
        elif case == "reservation_after":
            _first(c, monkeypatch, res={"at": (datetime.fromisoformat(c._rearm_issued_at)
                                               + timedelta(seconds=1)).isoformat()})
        elif case == "evidence_mismatch":
            rec, _ = _first(c, monkeypatch)
            rec["evidence"] = {**rec["evidence"], "filled_qty": "2"}
        elif case == "unattributed":
            _first(c, monkeypatch, confirms=[])
        elif case == "audit_twice":
            rec, _ = _first(c, monkeypatch)
            rec["settled_log"] = rec["settled_log"] * 2
        elif case == "not_settled":
            _first(c, monkeypatch, settled_at=None)
        elif case == "inventory":
            rec, _ = _first(c, monkeypatch, res={"con_id": 7777})
            rec["evidence"] = {**rec["evidence"], "con_id": "7777"}
            rec["settled_log"] = [{"detail": dict(rec["evidence"]), "at": rec["settled_at"]}]
        elif case == "not_first":
            _first(c, monkeypatch, res={"first": 0})
        n = len(ib.placed)
        with pytest.raises(BrokerError, match=R2_WHY[case]):
            await c.release_rearm_admission(req, deadline=deadline)
        assert "rearm_admission" in c.session.entry_blocks
        assert "rearm_admission" in wil.read_freezes(wil.freeze_path(c.orders))
        assert len(ib.placed) == n
        await c.aclose()
    run(go())


def test_r2_the_request_records_the_exact_session_and_scope(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="--scope"):
            _request(path, scope="everything")
        with pytest.raises(ValueError, match="--first-ref"):
            _request(path, first_ref=" ")
        with pytest.raises(ValueError, match="--session-until"):
            _request(path, session_until=NOW + timedelta(hours=9))
        got = _request(path, session_until=NOW + timedelta(minutes=10))
        req = rr.read_request(rr.path_for_db(_db(path)))[0]
        assert req["nonce"] == got["nonce"]
        assert req["session"] == {"ny_day": DAY.isoformat(), "from": NOW.isoformat(),
                                  "until": (NOW + timedelta(minutes=10)).isoformat()}
        assert req["scope"] == {"release": "rearm_admission", "first_ref": FIRST, "rearm_origin": req["rearm_origin"]}
        assert req["expires_at"] == (NOW + timedelta(minutes=10)).isoformat()     # never past the session
        res = await rr.process(c)
        assert res["outcome"] == "released" and res["nonce"] == got["nonce"]       # the result names this nonce
        await c.aclose()
    run(go())
