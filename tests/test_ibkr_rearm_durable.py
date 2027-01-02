"""Security on b3ed837: the re-arm's admission hold is durable, every pre-re-arm hold flag
survives unless the verb clears it audibly, only the engine start consumes the token, and
the re-armed start runs every check a normal start runs. Synthetic fixtures only."""

from __future__ import annotations

import json

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import stage2_risk
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_rearm import _audit, _held, _readback, _rearm, _restart
from tests.test_ibkr_rearm_release import _request, _running
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401


class Died(BaseException):
    """The process dies here (no handler runs)."""


async def _armed(tmp_path, monkeypatch):
    ib, c, path = await _held(tmp_path, monkeypatch)
    await _rearm(c, path)
    _restart(c)
    await c._on_reconciled_admission(c.session.connection_generation)
    assert wil.read_record(path)[0]["state"] == wil.RUNNING
    return ib, c, path


def _freezes(c):
    return wil.read_freezes(wil.freeze_path(c.orders))


# --- (1) the admission hold is durable: crash, reboot, takeover ------------------------------


def test_the_admission_hold_is_in_the_durable_freeze_file_before_the_cas(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        seen = {}
        real = wil.issue_rearm

        def cas(*a, **k):
            seen["freezes"] = dict(_freezes(c))
            seen["sha"] = k["token"]["freezes_sha256"]
            return real(*a, **k)
        monkeypatch.setattr(wil, "issue_rearm", cas)
        await _rearm(c, path)
        assert "rearm_admission" in seen["freezes"]                             # before the CAS
        assert seen["sha"] == wil.freeze_state(wil.freeze_path(c.orders))[0]   # bound in the token
        await c.aclose()
    run(go())


def test_a_crash_after_running_restarts_with_entries_held_and_no_takeover(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _armed(tmp_path, monkeypatch)
        rec = wil.read_record(path)[0]
        assert rec.get("rearm_origin")
        # the first-entry checkpoint tolerates the durable hold but never lifts it
        assert not any("rearm_admission" in b for b in stage2_risk._confirm_blocks(c))
        # crash: a new process sees only the durable state
        _restart(c)
        assert "rearm_admission" in c.session.entry_blocks
        # Stage 2 takeover never adopts a re-armed run (its admission was the dead process's)
        monkeypatch.setattr(c, "_stage2_on", lambda: True)
        assert c._takeover_candidate(rec) == "the record carries a sticky hold"
        with pytest.raises(RuntimeError):
            wil.takeover_running(path, rec, epoch_id=rec["epoch_id"], audit={})
        # the freeze file alone holds entries, even for a record without the re-arm marker
        c.session.entry_blocks.clear()
        c._load_entry_freezes()
        assert "rearm_admission" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_only_the_release_removes_the_durable_hold_and_keeps_every_other_freeze(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr import rearm_release as rr

    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        before = dict(_freezes(c))
        assert "rearm_admission" in before
        _request(path)
        res = await rr.process(c)
        assert res["outcome"] == "released", res
        after = _freezes(c)
        assert "rearm_admission" not in after
        assert after == {k: v for k, v in before.items() if k != "rearm_admission"}
        await c.aclose()
    run(go())


def test_the_release_refuses_when_the_durable_hold_is_missing(tmp_path, monkeypatch, s2):
    from stock_agent.ibkr import rearm_release as rr

    async def go():
        ib, c, path, _clock = await _running(tmp_path, monkeypatch)
        fpath = wil.freeze_path(c.orders)
        wil.write_freezes(fpath, {k: v for k, v in _freezes(c).items() if k != "rearm_admission"})
        _request(path)
        res = await rr.process(c)
        assert res["outcome"] == "refused" and "rearm_admission" in c.session.entry_blocks
        await c.aclose()
    run(go())


# --- (2) hold flags survive; only the engine consumes the token -----------------------------


def test_close_after_running_retires_to_all_writes_held_and_a_second_re_arm_works(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _armed(tmp_path, monkeypatch)
        had = wil.read_record(path)[0]["rearmed_from"]
        await c.aclose()
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and rec["all_writes"] is True                # never CLEAN
        assert bool(rec.get("post_probe")) is bool(had.get("post_probe"))            # restored
        assert "rearm_admission" in _freezes(c)
        _restart(c)                                                                   # the next start
        assert not c._interlock_armed and c._rearm_pending is None
        assert wil.all_writes_held(wil.read_record(path)[0])                          # the re-arm route stays open
        await c.aclose()
    run(go())


def test_an_operator_client_never_consumes_or_writes_a_rearmed_record(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        raw = path.read_bytes()
        c.rearm_consumer = False                       # an operator verb's client (set-stage, ...)
        _restart(c)
        assert c._rearm_pending is None and not c._interlock_armed
        assert "never consumes" in str(c._interlock_hold)
        assert c._on_reconciled_admission(c.session.connection_generation) is None
        await c._started()
        await c.aclose()
        assert path.read_bytes() == raw                # REARMED, unspent, for the engine start
    run(go())


def test_the_engine_closing_before_running_spends_the_token(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        tok = wil.read_record(path)[0]["rearm"]["token_id"]
        _restart(c)
        assert c._rearm_pending is not None
        await c.aclose()                                # before the re-proof ran
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and rec["all_writes"] is True and tok in rec["rearm_spent"]
    run(go())


def test_a_crash_during_the_re_proof_spends_the_token_at_the_next_start(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        tok = wil.read_record(path)[0]["rearm"]["token_id"]
        _restart(c)

        async def died():
            raise Died("crash during the re-proof reads (test)")
        monkeypatch.setattr(c, "rearm_inventory", died)
        with pytest.raises(Died):
            await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.REARMED and rec.get("rearm_proof_started")       # the durable mark
        monkeypatch.undo()
        _restart(c)                                                                   # the next start
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and rec["all_writes"] is True and tok in rec["rearm_spent"]
        assert not c._interlock_armed and c._rearm_pending is None
        c._rearm_seen = None
        await c.aclose()
    run(go())


@pytest.mark.parametrize("flag", ["proof_started", "bootstrap_burned", "fence"])
def test_the_re_arm_refuses_a_hold_it_never_clears(tmp_path, monkeypatch, s2, flag):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        if flag == "fence":
            monkeypatch.setattr(c, "_fence_post_probe", lambda: "the stage 1 probe was used (test)")
        else:
            rec = wil.read_record(path)[0]
            wil.cas(path, rec["nonce"], wil.HELD, expect=wil.HELD, **{flag: "2026-12-30T00:00:00+00:00"})
        raw = path.read_bytes()
        with pytest.raises(BrokerError, match="clear-all-writes-hold refused"):
            await _rearm(c, path)
        assert path.read_bytes() == raw and "rearm_admission" not in _freezes(c)
        await c.aclose()
    run(go())


def test_the_re_arm_names_what_it_clears(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        held = wil.read_record(path)[0]
        await _rearm(c, path)
        rec = wil.read_record(path)[0]
        want = sorted(k for k in wil.REARM_CLEARS if k in held)
        assert rec["rearm_cleared"] == want and "all_writes" in want
        assert wil.read_rearm_audit(path)[0][-1]["clears"] == want
        await c.aclose()
    run(go())


def test_a_failed_compare_and_clear_writes_refused_and_takes_its_freeze_back(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        before = dict(_freezes(c))

        def fail(*a, **k):
            raise RuntimeError("the write interlock changed (test)")
        monkeypatch.setattr(wil, "issue_rearm", fail)
        with pytest.raises(BrokerError, match="refused"):
            await _rearm(c, path)
        monkeypatch.undo()
        assert _audit(path) == ["refused"] and _freezes(c) == before
        assert (await _rearm(c, path))["state"] == wil.REARMED          # not stuck
        await c.aclose()
    run(go())


# --- (3) the re-armed start runs every check a normal start runs ----------------------------


@pytest.mark.parametrize("case", ["hooks", "mode", "cross_mode", "endpoint", "write_mode", "binding"])
def test_the_re_armed_start_has_the_normal_start_checks(tmp_path, monkeypatch, s2, case):
    from stock_agent.ibkr import client as cmod

    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        _restart(c)
        s = c.session
        if case == "hooks":
            c._hooks_missing = "the write hooks are missing (test)"
        elif case == "mode":
            monkeypatch.setattr(s, "is_paper_account", bool(c.settings.allow_live))      # the other mode
        elif case == "cross_mode":
            monkeypatch.setattr(cmod, "_cross_mode_reason", lambda *a: "a cross-mode pin (test)")
        elif case == "endpoint":
            monkeypatch.setattr(s, "endpoint_reason", lambda: "the endpoint is not the mode's (test)")
        elif case == "write_mode":
            monkeypatch.setattr(s, "write_mode_reason", lambda **k: "IBKR read-only: a session block (test)")
        elif case == "binding":
            rec = wil.read_record(path)[0]
            body = {**rec, "binding": {**rec["binding"], "expected_regime": "other"}}
            wil._write(path, body)
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and rec["all_writes"] is True and not c._interlock_armed
        await c.aclose()
    run(go())


# --- (4) the rehearsal never connects unless the record is the reviewed all-writes hold -----


def test_the_rehearsal_aborts_before_connecting_and_runs_scrubbed(tmp_path, monkeypatch, s2):
    import io
    import logging
    import shutil
    from types import SimpleNamespace

    from stock_agent import ibkr_operator as op

    async def setup():
        return await _held(tmp_path, monkeypatch)
    ib, c, path = run(setup())
    data = tmp_path / "rh"
    data.mkdir()
    shutil.copy2(path.parent / path.name.replace(".write-interlock", ""), data / op.ORDER_DB)
    shutil.copy2(path, data / (op.ORDER_DB + ".write-interlock"))
    rb = tmp_path / "rb.json"
    rb.write_text(json.dumps(run(_readback(c))))
    rb.chmod(0o600)
    calls = []

    def factory(config, store, fills):
        calls.append([f for h in logging.getLogger().handlers for f in h.filters if isinstance(f, op.Redactor)])
        return c
    args = SimpleNamespace(readback=str(rb), stop_perm=None, oca_digest=None,
                           interlock_sha256=wil.file_sha256(data / (op.ORDER_DB + ".write-interlock")))
    rec = wil.read_record(data / (op.ORDER_DB + ".write-interlock"))[0]
    wil.cas(data / (op.ORDER_DB + ".write-interlock"), rec["nonce"], wil.FAULT, expect=wil.HELD, why="test")
    args.interlock_sha256 = wil.file_sha256(data / (op.ORDER_DB + ".write-interlock"))
    out = io.StringIO()
    assert op._rehearse_locked(data, args, None, out, factory) == 1
    assert calls == [] and "nothing connected" in out.getvalue()                 # never connected
    shutil.copy2(path, data / (op.ORDER_DB + ".write-interlock"))
    args.interlock_sha256 = wil.file_sha256(path)
    op._rehearse_locked(data, args, None, io.StringIO(), factory)
    assert calls and calls[0]                                                      # scrubbed while connected
    run(c.aclose())
