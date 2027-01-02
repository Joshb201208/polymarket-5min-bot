"""Risk 30 Dec: the reviewed re-arm of an all-writes HELD record (clear-all-writes-hold),
its start re-proof, the read-only rehearsal and the 300 s spacing of forced closes.
Synthetic fixtures only (no real ids, accounts or prices)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import stage2_risk
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _fill_parent, _leg, _s2_client, _send, run, s2  # noqa: F401


async def _held(tmp_path, monkeypatch):
    """One filled, PROTECTED bracket; the emergency stop left every write HELD, durably."""
    ib, c = await _s2_client(tmp_path, monkeypatch)
    await _send(c)
    _fill_parent(ib, c)
    assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PROTECTED
    path = wil.interlock_path(c.orders)
    epoch = c.orders.get_state(wil.EPOCH_KEY)
    if epoch is None:                          # the fixture's DB has no init epoch: give it one
        epoch = "e" * 16
        c.orders.put_state(wil.EPOCH_KEY, epoch, at=datetime.now(timezone.utc))
    rec = wil.read_record(path)[0]
    if rec.get("epoch_id") != epoch:           # as init-orders-db: the record carries the epoch
        rec = wil.cas(path, rec["nonce"], rec["state"], expect=rec["state"], epoch_id=epoch)
    if "binding" not in rec:                   # as a bootstrap-cleared start: the record's binding
        wil.cas(path, rec["nonce"], rec["state"], expect=rec["state"], binding=c.bootstrap_binding())
    wil.hold_all_writes(path, by="test", reason="emergency stop (test)")
    c.rearm_consumer = True                    # the engine's client (Security on b3ed837 (2))
    return ib, c, path


async def _readback(c):
    inv, _read, why = await c.rearm_inventory()
    assert why is None
    return json.loads(json.dumps(inv))           # what the operator's JSON file carries


async def _rearm(c, path, readback=None, **kw):
    args = dict(by="operator", proof="independent readback (test)", interlock_sha256=wil.file_sha256(path),
                readback=readback if readback is not None else await _readback(c))
    args.update(kw)
    return await c.clear_all_writes_hold(**args)


def _audit(path):
    return [r["state"] for r in wil.read_rearm_audit(path)[0]]


def _restart(c):
    """What the next start does with the durable record (same store and fake broker)."""
    c._interlock_armed, c._interlock_hold, c._rearm_pending, c._rearm_seen = False, None, None, None
    c.session.entry_blocks.clear()
    c._arm_interlock()


def test_the_readback_schema_is_strict_and_canonical():
    inv = {"positions": [{"con_id": 7, "qty": "2.0"}, {"con_id": 8, "qty": "0"}],
           "orders": [{"perm": 5, "con_id": 7, "action": "SELL", "type": "STP", "qty": "2", "aux": "9.50",
                       "oca_digest": "oca:none", "tif": "GTC", "outside_rth": False, "parent_perm": 4,
                       "status": "Submitted", "remaining": "2"}],
           "executions": [{"exec_id": "x.1", "perm": 4, "con_id": 7, "side": "BOT", "shares": "2"}]}
    same = json.loads(json.dumps(inv))
    same["positions"].reverse()
    same["orders"][0]["aux"] = "9.5"
    assert wil.rearm_digest(inv) == wil.rearm_digest(same)          # order and decimal form do not matter
    for k, v in (("tif", "DAY"), ("outside_rth", True), ("parent_perm", 0), ("status", "PreSubmitted"),
                 ("remaining", "1")):                                  # each protective field is bound
        assert wil.rearm_digest({**inv, "orders": [{**inv["orders"][0], k: v}]}) != wil.rearm_digest(inv)
    for bad in ({**inv, "extra": []}, {**inv, "orders": [{**inv["orders"][0], "action": "BUYX"}]},
                {**inv, "orders": inv["orders"] * 2}, {**inv, "positions": [{"con_id": 7}]},
                {**inv, "orders": [{**inv["orders"][0], "outside_rth": "false"}]},
                {**inv, "orders": [{**inv["orders"][0], "parent_perm": -1}]},
                {**inv, "orders": [{**inv["orders"][0], "remaining": "two"}]},
                {**inv, "orders": [{k: v for k, v in inv["orders"][0].items() if k != "tif"}]}):
        with pytest.raises(ValueError):
            wil.rearm_digest(bad)


def test_the_reviewed_re_arm_then_the_start_re_proof_gives_running_with_entries_held(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        c.freeze_entries("bracket_echo", "an unrelated freeze (test)")
        before = wil.read_record(path)[0]
        n = len(ib.placed)
        got = await _rearm(c, path)
        assert got["admission"] == "held" and got["state"] == wil.REARMED
        rec = wil.read_record(path)[0]
        tok = rec["rearm"]["token_id"]
        assert rec["state"] == wil.REARMED and rec["epoch_id"] == before["epoch_id"]
        assert rec["rearmed_from"]["nonce"] == before["nonce"] and rec["rearm"]["from_nonce"] == before["nonce"]
        assert _audit(path) == ["rearmed"]
        # the other freezes untouched; Security on b3ed837 (1): the admission hold is durable
        assert set(wil.read_freezes(wil.freeze_path(c.orders))) == {"bracket_echo", "rearm_admission"}
        _restart(c)
        assert c._rearm_pending is not None and not c._interlock_armed
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.RUNNING and rec["rearm_origin"] == tok
        assert tok in rec["rearm_spent"]
        assert c._interlock_armed and "rearm_admission" in c.session.entry_blocks    # RUNNING is not admission
        assert len(ib.placed) == n                                                    # nothing sent
        # the first-entry checkpoint tolerates the re-arm block but never lifts it
        assert not any("rearm_admission" in b for b in stage2_risk._confirm_blocks(c))
        assert "rearm_admission" in c.session.entry_blocks
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["sha", "readback", "not_held", "audit_open", "epoch"])
def test_the_re_arm_refuses_on_any_mismatch_and_changes_nothing(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        kw = {}
        if case == "sha":
            kw["interlock_sha256"] = "0" * 64
        elif case == "readback":
            rb = await _readback(c)
            rb["positions"][0]["qty"] = str(int(float(rb["positions"][0]["qty"])) + 1)
            kw["readback"] = rb
        elif case == "not_held":
            rec = wil.read_record(path)[0]
            wil.cas(path, rec["nonce"], wil.FAULT, expect=wil.HELD, why="test")
        elif case == "audit_open":
            wil._write(wil.rearm_audit_path(path), [{"state": "rearming", "at": "x"}])
        elif case == "epoch":
            c.orders.put_state(wil.EPOCH_KEY, "f" * 16, at=datetime.now(timezone.utc))
        raw = path.read_bytes()
        with pytest.raises(BrokerError, match="clear-all-writes-hold refused"):
            await _rearm(c, path, **kw)
        assert path.read_bytes() == raw                                   # the record is untouched
        await c.aclose()
    run(go())


def test_a_crash_after_the_audit_before_the_cas_stays_held(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)

        class Died(BaseException):
            """The process dies between the audit and the CAS (no handler runs)."""

        def crash(*a, **k):
            raise Died("crash between the audit and the CAS (test)")
        monkeypatch.setattr(wil, "issue_rearm", crash)
        with pytest.raises(Died):
            await _rearm(c, path)
        monkeypatch.undo()
        assert _audit(path) == ["rearming"] and wil.read_record(path)[0]["state"] == wil.HELD
        with pytest.raises(BrokerError, match="did not finish"):        # the verb refuses again
            await _rearm(c, path)
        _restart(c)
        assert c._rearm_pending is None and not c._interlock_armed          # the start holds
        await c.aclose()
    run(go())


def test_a_crash_after_the_cas_before_the_audit_closes_holds_at_the_start(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        real = wil._write
        calls = []

        def write(p, body):
            calls.append(p)
            if p == wil.rearm_audit_path(path) and len(calls) > 1:
                raise OSError("crash before the closing audit (test)")
            return real(p, body)
        monkeypatch.setattr(wil, "_write", write)
        with pytest.raises(Exception):
            await _rearm(c, path)
        monkeypatch.setattr(wil, "_write", real)
        assert wil.read_record(path)[0]["state"] == wil.REARMED and _audit(path) == ["rearming"]
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and wil.all_writes_held(rec) and not c._interlock_armed
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["expired", "spent", "inventory", "stop_filled", "stop_cancelled", "binding"])
def test_the_start_re_proof_holds_on_any_change(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        rec = wil.read_record(path)[0]
        tok = rec["rearm"]["token_id"]
        if case == "expired":
            tok_ = {**rec["rearm"], "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}
            _tamper(path, rec, rearm=tok_)
        elif case == "spent":
            _tamper(path, rec, rearm_spent=[*(rec.get("rearm_spent") or []), tok])
        elif case == "inventory":
            monkeypatch.setattr(wil, "rearm_digest", lambda inv: "rearm:changed")
        elif case in ("stop_filled", "stop_cancelled"):
            monkeypatch.setattr(type(c), "_group_protection",
                                lambda self, g, read=None: _async((Protection.UNPROTECTED, f"the stop {case} (test)")))
        elif case == "binding":
            monkeypatch.setattr(type(c), "_rearm_binding", lambda self: {"build": "other"})
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and wil.all_writes_held(rec) and not c._interlock_armed
        assert tok in rec["rearm_spent"]                                   # never reusable
        await c.aclose()
    run(go())


def _tamper(path, rec, **kw):
    """The record as the case needs it (a direct write: the CAS rules forbid it on purpose)."""
    keep = {k: v for k, v in rec.items() if k not in ("v", "state", "at", "nonce", "pid")}
    wil.write_state(path, wil.REARMED, **{**keep, **kw})


async def _async(v):
    return v


def test_a_competing_start_loses_the_cas_and_holds(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        _restart(c)
        rec = wil.read_record(path)[0]
        wil.cas(path, rec["nonce"], wil.HELD, expect=wil.REARMED, why="another start won (test)")
        await c._on_reconciled_admission(c.session.connection_generation)
        assert wil.read_record(path)[0]["state"] == wil.HELD and not c._interlock_armed
        await c.aclose()
    run(go())


def test_a_reconnect_during_the_re_arm_read_refuses(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        rb = await _readback(c)
        real = type(c)._rearm_gaps

        async def moved(self, inv, read, provisional=False):
            got = await real(self, inv, read, provisional=provisional)
            self.session.connection_generation += 1                   # a reconnect under the read
            return got
        monkeypatch.setattr(type(c), "_rearm_gaps", moved)
        raw = path.read_bytes()
        with pytest.raises(BrokerError, match="changed during the re-arm"):
            await _rearm(c, path, readback=rb)
        assert path.read_bytes() == raw and _audit(path) == []
        await c.aclose()
    run(go())


def test_a_timeout_during_the_re_arm_read_refuses(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        rb = await _readback(c)
        ib.all_open_drop_ends = 1
        raw = path.read_bytes()
        with pytest.raises(BrokerError):
            await _rearm(c, path, readback=rb)
        assert path.read_bytes() == raw and _audit(path) == []
        await c.aclose()
    run(go())


def test_the_operator_verb_reads_the_readback_file_safely(tmp_path):
    from stock_agent import ibkr_operator as op
    good = tmp_path / "rb.json"
    good.write_text(json.dumps({"positions": [], "orders": [], "executions": []}))
    good.chmod(0o600)                       # Security on b3ed837 (5): 0600 only (setup)
    assert op.read_readback(str(good)) == {"positions": [], "orders": [], "executions": []}
    link = tmp_path / "link.json"
    link.symlink_to(good)
    big = tmp_path / "big.json"
    big.write_text(" " * (op.READBACK_MAX + 1))
    big.chmod(0o600)
    loose = tmp_path / "loose.json"         # Security on b3ed837 (5): group / other bits
    loose.write_text("{}")
    loose.chmod(0o644)
    dup = tmp_path / "dup.json"             # a repeated key
    dup.write_text('{"positions": [], "positions": []}')
    dup.chmod(0o600)
    fifo = tmp_path / "fifo.json"           # a FIFO never blocks the verb
    os.mkfifo(fifo)
    for bad in (link, big, tmp_path, loose, dup, fifo):
        with pytest.raises(ValueError):
            op.read_readback(str(bad))
    assert "clear-all-writes-hold" in op.CONNECTING
    assert op.ORDER_DB + ".write-interlock-rearm-audit" in op.INIT_REFUSES
    line = op._summary("clear-all-writes-hold", type("A", (), {"proof": "readback done (test)"})(), {})
    assert "readback done (test)" in line and "new entries stay held" in line


def test_the_rehearsal_masks_digits():
    from stock_agent import ibkr_operator as op
    assert op._no_ids("perm 123456 qty 7 at 41.25") == "perm [n] qty # at #.#"


def test_the_rehearsal_writes_nothing_in_data_dir_and_prints_pass_fail(tmp_path, monkeypatch, s2):
    import shutil
    from types import SimpleNamespace

    from stock_agent import ibkr_operator as op

    async def setup():
        return await _held(tmp_path, monkeypatch)
    ib, c, path = run(setup())
    data = tmp_path / "rh"
    data.mkdir()
    src = path.parent / path.name.replace(".write-interlock", "")
    shutil.copy2(src, data / op.ORDER_DB)
    shutil.copy2(path, data / (op.ORDER_DB + ".write-interlock"))
    before = {p.name: p.read_bytes() for p in data.iterdir()}
    rb = tmp_path / "rb.json"
    rb.write_text(json.dumps(run(_readback(c))))
    rb.chmod(0o600)
    out = __import__("io").StringIO()
    args = SimpleNamespace(readback=str(rb), stop_perm=None, oca_digest=None, interlock_sha256=wil.file_sha256(path))
    seen = {}

    def factory(config, store, fills):
        seen["store"] = store
        return c                                        # the connected fake (its own store)
    op._rehearse_locked(data, args, None, out, factory)
    text = out.getvalue()
    assert {p.name: p.read_bytes() for p in data.iterdir()} == before          # nothing written
    assert "PASS  fixed bracket check, group #" in text or "fixed bracket check" in text
    assert "settled-cash parse" in text and "re-arm: inventory equals the readback file" in text
    lines = [ln for ln in text.splitlines() if ln.startswith(("PASS", "FAIL"))]
    assert lines and all(not any(ch.isdigit() for ch in ln.split("  (")[-1]) for ln in lines if "  (" in ln)
    assert not seen["store"].s2_witness                                         # never the real witness



def _fill_copy(f, **kw):
    from dataclasses import replace
    return replace(f, execution=replace(f.execution, **kw))


@pytest.mark.parametrize("case", ["unscoped_order", "unscoped_exec", "foreign_exec", "correction", "shares"])
def test_the_re_arm_refuses_unscoped_rows_and_unreconciled_executions(tmp_path, monkeypatch, s2, case):
    """Risk on b3ed837 (2): unscoped rows refuse (never skipped); every fresh execution is
    exactly a journalled parent execution (not only the parent sums)."""
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        rb = None
        f0 = ib.executions[-1]
        if case == "unscoped_order":
            real = type(c)._bracket_read

            async def br(self):
                t, pos = await real(self)
                t.wire = (*t.wire, {**t.wire[0], "account": "", "perm": 77})
                return t, pos
            rb = await _readback(c)
            monkeypatch.setattr(type(c), "_bracket_read", br)
            assert "unscoped" in (await c.rearm_inventory())[2]
        elif case == "unscoped_exec":
            rb = await _readback(c)
            ib.executions.append(_fill_copy(f0, acctNumber="", execId="0000zz.01"))
            assert "unscoped" in (await c.rearm_inventory())[2]
        elif case == "foreign_exec":
            ib.executions.append(_fill_copy(f0, execId="0000zz.01"))           # not journalled
        elif case == "correction":
            ib.executions.append(_fill_copy(f0, execId=f0.execution.execId.rsplit(".", 1)[0] + ".02"))
        elif case == "shares":
            ib.executions[-1] = _fill_copy(f0, shares=f0.execution.shares + 1)
        raw = path.read_bytes()
        with pytest.raises(BrokerError, match="clear-all-writes-hold refused"):
            await _rearm(c, path, readback=rb)
        assert path.read_bytes() == raw and _audit(path) == []
        await c.aclose()
    run(go())


def test_a_stop_that_is_not_gtc_is_not_re_armable(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        inv, read, _why = await c.rearm_inventory()
        for k, v in (("tif", "DAY"), ("outside_rth", True), ("parent_perm", 424242), ("status", "PendingCancel"),
                     ("remaining", "0")):                     # the re-arm's own field check, each field
            bad = {**inv, "orders": [{**inv["orders"][0], k: v}]}
            assert "STP GTC" in (await c._rearm_gaps(bad, read))
        assert await c._rearm_gaps(inv, read) is None
        ib.wire_order(_leg(ib, "-sl")).tif = "DAY"           # and end to end (the protection check too)
        raw = path.read_bytes()
        with pytest.raises(BrokerError, match="clear-all-writes-hold refused"):
            await _rearm(c, path)
        assert path.read_bytes() == raw
        await c.aclose()
    run(go())


def test_an_open_freeze_clear_audit_refuses_the_re_arm(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        fpath = wil.freeze_path(c.orders)
        (fpath.parent / (fpath.name + "-audit")).write_text(json.dumps([{"state": "clearing"}]), encoding="utf-8")
        (fpath.parent / (fpath.name + "-audit")).chmod(0o600)          # as the bot writes it (setup)
        raw = path.read_bytes()
        with pytest.raises(BrokerError, match="did not finish"):
            await _rearm(c, path)
        assert path.read_bytes() == raw
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["new_freeze", "freeze_audit_open"])
def test_a_freeze_change_after_the_re_arm_holds_the_start(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        assert wil.read_record(path)[0]["rearm"]["freezes_sha256"]
        if case == "new_freeze":
            c.freeze_entries("bracket_echo", "a freeze after the re-arm (test)")
        else:
            fpath = wil.freeze_path(c.orders)
            (fpath.parent / (fpath.name + "-audit")).write_text(json.dumps([{"state": "clearing"}]),
                                                                encoding="utf-8")
            (fpath.parent / (fpath.name + "-audit")).chmod(0o600)
        _restart(c)
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and wil.all_writes_held(rec) and not c._interlock_armed
        await c.aclose()
    run(go())


def test_the_expiry_is_checked_inside_the_consumption_cas(tmp_path, monkeypatch, s2):
    """Risk on b3ed837 (3): a token that expires after the re-proof's own check is still
    refused by the compare-and-set itself (under the write mutex)."""
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        rec = wil.read_record(path)[0]
        tok = rec["rearm"]["token_id"]
        _tamper(path, rec, rearm={**rec["rearm"], "expires_at":
                                  (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
        rec = wil.read_record(path)[0]
        with pytest.raises(RuntimeError, match="expired"):
            wil.cas(path, rec["nonce"], wil.RUNNING, expect=wil.REARMED, rearm_proof=tok, rearm_origin=tok)
        assert wil.read_record(path)[0]["state"] == wil.REARMED
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["no_readback", "wrong_sha", "pass"])
def test_the_rehearsal_passes_only_with_the_independent_readback_and_the_reviewed_record(
        tmp_path, monkeypatch, s2, case):
    """Risk on b3ed837 (4): PASS needs the supplied readback equal to the broker read and the
    reviewed interlock sha256; the rehearsal's own connection never counts as the readback."""
    import shutil
    from types import SimpleNamespace

    from stock_agent import ibkr_operator as op

    async def setup():
        return await _held(tmp_path, monkeypatch)
    ib, c, path = run(setup())
    data = tmp_path / "rh"
    data.mkdir()
    src = path.name.replace(".write-interlock", "")
    for f in path.parent.iterdir():               # the DB with its sidecars (-wal / -shm: the epoch row)
        if f.name == src or f.name in (src + "-wal", src + "-shm"):
            shutil.copy2(f, data / (op.ORDER_DB + f.name[len(src):]))
    # R7 (c30a336): the held record is bound to this (real) data dir, as on the host; the
    # rehearsal's store is its temporary copy, so the real dir must be what is compared
    rec = wil.read_record(path)[0]
    keep = {k: v for k, v in rec.items() if k not in ("v", "state", "at", "nonce", "pid")}
    keep["binding"] = {**rec["binding"], "data_dir": os.path.realpath(str(data))}
    wil.write_state(data / (op.ORDER_DB + ".write-interlock"), rec["state"], **keep)
    path = data / (op.ORDER_DB + ".write-interlock")
    rb = tmp_path / "rb.json"
    rb.write_text(json.dumps(run(_readback(c))))
    rb.chmod(0o600)
    args = SimpleNamespace(readback=None if case == "no_readback" else str(rb), stop_perm=None, oca_digest=None,
                           interlock_sha256="0" * 64 if case == "wrong_sha" else wil.file_sha256(path))
    out = __import__("io").StringIO()
    def factory(config, store, fills):
        c.orders = store              # R7: the double is bound to the temporary copy, as the real factory
        return c
    code = op._rehearse_locked(data, args, None, out, factory)
    text = out.getvalue()
    if case == "pass":            # (the fixture has no witness config or spend proof: those items FAIL here)
        assert "PASS  re-arm: inventory equals the readback file" in text
        assert "PASS  re-arm: build, account, endpoint and epoch known and the held record's" in text
        assert "PASS  write interlock is the record the operator reviewed (sha256)" in text
    else:
        assert code == 1 and '"ok": false' in text
        assert ("FAIL  readback file" in text) if case == "no_readback" else ("FAIL  write interlock is the record" in text)
    with pytest.raises(SystemExit):
        op._parser().parse_args(["rehearse"])                       # both inputs are required


def test_the_45_minutes_bound_the_re_proof_cas_from_issue_not_the_process_start(tmp_path, monkeypatch, s2):
    """Risk on c30a336 (R6): the limit is on the completion of the re-proof CAS, measured from
    the token's issue. A start well inside the window whose reads end after it is HELD."""
    async def go():
        ib, c, path = await _held(tmp_path, monkeypatch)
        await _rearm(c, path)
        rec = wil.read_record(path)[0]
        tok = rec["rearm"]
        issued, exp = datetime.fromisoformat(tok["issued_at"]), datetime.fromisoformat(tok["expires_at"])
        assert exp - issued == timedelta(minutes=45) and wil.REARM_TTL_S == 45 * 60
        _restart(c)                                   # the process starts at once: well in time
        real_dt, real_inv = wil.datetime, type(c).rearm_inventory

        class Late(real_dt):
            @classmethod
            def now(cls, tz=None):
                return real_dt.now(tz) + timedelta(minutes=46)

        async def slow(self):
            got = await real_inv(self)
            monkeypatch.setattr(wil, "datetime", Late)    # the reads ended after the window
            return got
        monkeypatch.setattr(type(c), "rearm_inventory", slow)
        n = len(ib.placed)
        await c._on_reconciled_admission(c.session.connection_generation)
        rec = wil.read_record(path)[0]
        assert rec["state"] == wil.HELD and wil.all_writes_held(rec) and not c._interlock_armed
        assert tok["token_id"] in rec["rearm_spent"] and len(ib.placed) == n
        monkeypatch.setattr(wil, "datetime", real_dt)
        await c.aclose()
    run(go())
