"""Risk / lead rulings on a74bc63 (3 Dec 2026): the production write interlock, end to end.

- (1)(2)(8) a MISSING interlock is HELD for every persistent store, including a store the
  scheduler auto-creates on an empty dir; init-orders-db writes BOOTSTRAP before the DB.
- (9) no SELL reservation release while the interlock is held or not this process's own.
- the ONE clear in this release: the real dress script, --clear-bootstrap, in one process on
  one connection (zero inventory, read_only Gateway mode), then the bot's first start
  re-proves the account empty before it arms writes. No hand-made dress lines.
Synthetic data only (U0000001, 0000-padded ids). These tests opt out of the conftest's
synthetic clean record (real_interlock).
"""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.test_ibkr_dress_rehearsal import _load, _restore_logging  # noqa: F401
from tests.test_ibkr_entry_fence import _alerts, _client, _exit
from tests.test_ibkr_equity import _MARKER, _gateway_marker, make, run, write_marker  # noqa: F401
from tests.test_ibkr_n_rulings import _restart

pytestmark = pytest.mark.real_interlock
DB = "ibkr_orders.sqlite3"


def _rec(p):
    return wil.read_record(p)[0]


# ================================================================ (1)(2)(3)(8) missing = held

def test_an_auto_created_store_on_an_empty_dir_is_held_not_clean(tmp_path):
    """Risk repro: make_order_store on an empty dir + connect armed RUNNING with no init and
    no dress. Now: an explicit HELD record (not clearable here), every write held, a page."""
    async def go():
        ib, c = make()
        c.orders = SqliteOrderStore(tmp_path / DB)
        seen = _alerts(c)
        assert await c.connect()
        try:
            assert c._interlock_hold and not c._interlock_armed
            rec = _rec(tmp_path / (DB + ".write-interlock"))
            assert rec["state"] == wil.HELD and "missing" in rec["why"]
            assert any(lvl == "critical" and "write interlock" in title for lvl, title, _b in seen)
            with pytest.raises(BrokerError, match="write interlock"):
                c._order_gate("submit")
        finally:
            await c.aclose()
            assert _rec(tmp_path / (DB + ".write-interlock"))["state"] == wil.HELD   # never clean
            c.orders.close()
    run(go())


def test_init_writes_bootstrap_before_the_db_so_a_crash_between_is_held(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from stock_agent import ibkr_operator as op
    from stock_agent.ibkr import orders_store

    def boom(self, *a, **k):
        raise OSError(5, "I/O error (test crash point)")
    monkeypatch.setattr(orders_store.SqliteOrderStore, "__init__", boom)
    out = []

    class Out:
        def write(self, s):
            out.append(s)

        def flush(self):
            pass
    alerts = SimpleNamespace(alert=lambda *a, **k: None, flush=None)
    assert op._init_locked(tmp_path, "operator", SimpleNamespace(DATA_DIR=tmp_path), lambda _c: alerts, Out()) == 1
    assert not (tmp_path / DB).exists()
    assert _rec(tmp_path / (DB + ".write-interlock"))["state"] == wil.BOOTSTRAP    # held from the first write
    assert wil.read_state(tmp_path / (DB + ".write-interlock"))[1]


# ================================================================ (9) no release while held

def _wal_fails_once(c):
    real = c.orders._latch_wal_write
    state = {"n": 0}

    def wal(ev):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError(28, "No space left on device")
        return real(ev)
    c.orders._latch_wal_write = wal


def test_a_lost_filled_0_then_cancelled_0_keeps_the_sell_reservation_across_restart(tmp_path):
    """Risk third BLOCK, exact sequence: WAL OSError only on the raw Filled/0, then the exact
    Cancelled/0 arrives, then a restart: the reservation must survive (interlock held)."""
    async def go():
        ib, c = await _client_clean(tmp_path)
        await c.submit_order(_exit(29, "sa-exit-0001"))
        t = ib._trades[-1]
        _wal_fails_once(c)
        ib.status(t, "Filled", filled=0)
        assert c._interlock_hold and _rec(_path(c))["state"] == wil.FAULT
        ib.status(t, "Cancelled", filled=0)
        await c._settle_sells("SPYX", int(t.contract.conId))
        assert "sa-exit-0001" in c.orders.open_sell_intents()        # in-process: not released
        assert c.orders.sell_cum_latch("sa-exit-0001") is not None   # evidence still recorded
        c2 = await _restart(tmp_path, c, ib)
        try:
            assert c2._interlock_hold
            assert "sa-exit-0001" in c2.orders.open_sell_intents()   # the resync released nothing
            assert await c2.resolve_sell("sa-exit-0001", by="operator") is False   # nor does resolve
            assert "sa-exit-0001" in c2.orders.open_sell_intents()
        finally:
            await c2.aclose()
            c2.orders.close()
    run(go())


def test_a_changed_record_holds_the_write_boundary_and_every_release(tmp_path):
    """Risk (1): runtime re-read requires this process's own RUNNING (same nonce); an
    unrelated CLEAN (or any change) holds."""
    async def go():
        ib, c = await _client_clean(tmp_path)
        await c.submit_order(_exit(29, "sa-exit-0001"))
        t = ib._trades[-1]
        wil.write_state(_path(c), wil.CLEAN, by="someone else")       # another writer
        ib.status(t, "Cancelled", filled=0)
        await c._settle_sells("SPYX", int(t.contract.conId))
        try:
            assert "sa-exit-0001" in c.orders.open_sell_intents()
            assert c._interlock_hold and "not this process's own" in c._interlock_hold
            with pytest.raises(BrokerError, match="write interlock"):
                c._order_gate("submit")
            c._order_gate("cancel")                                     # own exact cancels still go
        finally:
            await c.aclose()
            assert _rec(_path(c))["by"] == "someone else"              # aclose did not overwrite it
            c.orders.close()
    run(go())


def _path(c):
    return wil.interlock_path(c.orders)


async def _client_clean(tmp_path):
    wil.write_state(tmp_path / "orders.sqlite3.write-interlock", wil.CLEAN, by="test-fixture")
    return await _client(tmp_path, stage=2, lot=29)


# ================================================================ the bootstrap clear, end to end

PROOF = "account flat at IBKR, no orders (test)"


def _epoch(tmp_path):
    """A new epoch made by the real init-orders-db (risk (2): epoch identity + init done)."""
    from types import SimpleNamespace

    from stock_agent import ibkr_operator as op

    data = tmp_path / "data"
    data.mkdir()
    out: list = []

    class Out:
        def write(self, s):
            out.append(s)

        def flush(self):
            pass
    alerts = SimpleNamespace(alert=lambda *a, **k: None, flush=None)
    assert op._init_locked(data, "operator", SimpleNamespace(DATA_DIR=data), lambda _c: alerts, Out()) == 0, out
    rec = _rec(data / (DB + ".write-interlock"))
    assert rec["state"] == wil.BOOTSTRAP and rec["init_complete"] is True
    return data


@pytest.fixture
def dress(tmp_path, monkeypatch, capsys):
    """Run the REAL scripts/ibkr_dress_rehearsal.py against the mini fake."""
    import stock_agent.ibkr.ib_api as ib_api

    holder = {"tweak": None}

    def mk():
        ib, _c = make()
        ib.now = datetime.now(timezone.utc)
        ib.positions = []
        if holder["tweak"]:
            holder["tweak"](ib)
        holder["ib"] = ib
        return ib
    monkeypatch.setattr(ib_api, "make_ib", mk)
    pin = tmp_path / "account"
    pin.write_text("IBKR_ACCOUNT=U0000001\n")
    for k in list(os.environ):
        if k.startswith("IBKR_"):
            monkeypatch.delenv(k)
    mdir = tmp_path / "marker"
    mdir.mkdir()
    holder["mode"] = Path(write_marker(mdir, mode="read_only\n"))
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", str(holder["mode"]))
    monkeypatch.setenv("IBKR_EXPECTED_REGIME", "cash")

    def go(data, *extra, clear=True):
        args = ["--data-dir", str(data), "--account-file", str(pin), "--timeout", "20"]
        if clear:
            args += ["--clear-bootstrap", "--by", "operator", "--proof", PROOF]
        rc = _load(Path.cwd()).main(args + list(extra))
        out = capsys.readouterr().out
        rows = {json.loads(ln)["check"]: json.loads(ln) for ln in out.splitlines() if ln.startswith("{")}
        assert holder["ib"].placed == [] and holder["ib"].cancelled == []      # no live socket writes
        assert "U0000001" not in out
        return rc, out, rows
    go.holder = holder
    return go


_PHASE: dict[str, tuple] = {}


def _phase_marker(data) -> None:
    """Risk da1 (2) / lead ruling 4 Dec: the phase-correct Gateway marker for a start. A start
    from cleared_bootstrap (Gateway A) runs read_only; any other start (Gateway B) runs
    write_enabled. Only a marker this harness owns is changed (the fixture default or its own
    last write, unmodified since); a marker a test wrote itself stays as written."""
    mp = Path(_MARKER["path"])
    seen = (mp.read_text(), mp.stat().st_mtime_ns)
    last = _PHASE.get(str(mp))
    if not (seen == last if last is not None else seen[0] == "write_enabled\n"):
        return
    try:
        state = json.loads((data / (DB + ".write-interlock")).read_text()).get("state")
    except (OSError, ValueError, AttributeError):
        state = None
    mp.write_text("read_only\n" if state == wil.CLEARED else "write_enabled\n")
    _PHASE[str(mp)] = (mp.read_text(), mp.stat().st_mtime_ns)


def _boot(data, *, tweak=None, marker: str | None = None, must_connect: bool = True):
    """The bot's first production start on that data dir (same pin and endpoint), on the
    phase-correct Gateway marker (A read_only, B write_enabled) unless ``marker`` forces one."""
    async def go():
        if marker is None:
            _phase_marker(data)
        else:
            Path(_MARKER["path"]).write_text(marker)
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
        c.clock = lambda: ib.now
        ib.positions = []
        if tweak:
            tweak(ib)
        c.orders = SqliteOrderStore(data / DB)
        seen = _alerts(c)
        ok = await c.connect()
        assert ok or not must_connect
        return ib, c, seen
    return go()


def test_the_real_dress_clears_a_new_empty_epoch_and_the_first_start_re_proves_it(tmp_path, dress):
    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    nonce0 = _rec(p)["nonce"]
    rc, out, rows = dress(data)
    assert rc == 0 and out.rstrip().endswith("RESULT PASS"), out
    rec = _rec(p)
    assert rows["clear_bootstrap"]["cleared"] is True and rec["state"] == wil.CLEARED
    assert rec["prior_nonce"] == nonce0 and rec["nonce"] != nonce0 and rec["by"] == "operator"
    b = rec["binding"]
    assert b["data_dir"] == os.path.realpath(data) and b["endpoint"] == "127.0.0.1:4001/17"
    assert len(b["account_fp"]) == 12 and "U0000001" not in p.read_text()
    assert b["producer_sha256"] == wil.file_sha256(Path.cwd() / "scripts/ibkr_dress_rehearsal.py")
    assert rec["inventory"] == {"positions": 0, "open_orders": 0, "executions": 0,
                                "generation": rec["inventory"]["generation"]}
    assert wil.read_state(p)[1]                                   # cleared_bootstrap is still held

    async def first_start():
        ib, c, seen = await _boot(data)
        try:
            assert c._interlock_hold is None and c._interlock_armed
            assert _rec(p)["state"] == wil.RUNNING                 # its own nonce, armed
        finally:
            await c.aclose()
            c.orders.close()
        assert _rec(p)["state"] == wil.CLEAN                       # clean stop: approve-probe may run
    run(first_start())


@pytest.mark.parametrize("case", ["open_order", "position", "execution", "write_mode", "fault", "running",
                                  "held", "short_proof", "slow"])
def test_the_dress_clear_refuses_anything_but_a_provably_empty_new_epoch(tmp_path, dress, case):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import stock

    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    if case in ("fault", "running", "held"):
        wil.write_state(p, {"fault": wil.FAULT, "running": wil.RUNNING, "held": wil.HELD}[case], why="test")
    before = p.read_bytes()
    extra: tuple = ()
    if case == "open_order":
        dress.holder["tweak"] = lambda ib: ib.add_foreign(symbol="SPYX", action="SELL", qty=1, client_id=0,
                                                          order_id=1)
    elif case == "position":
        dress.holder["tweak"] = lambda ib: ib.positions.append(Position("U0000001", stock("SPYX"), 1, 40.0))
    elif case == "execution":
        def tweak(ib):
            orig = ib.reqExecutionsAsync

            async def one(*a, **k):
                got = await orig(*a, **k)
                return list(got) + [object()]
            ib.reqExecutionsAsync = one
        dress.holder["tweak"] = tweak
    elif case == "write_mode":
        dress.holder["mode"].write_text("write_enabled\n")
    elif case == "short_proof":
        extra = ("--proof", "too short")
    elif case == "slow":
        import stock_agent.ibkr.client as cl
        cl.IbkrClient.BOOTSTRAP_READ_S, saved = -1.0, cl.IbkrClient.BOOTSTRAP_READ_S
    try:
        rc, out, rows = dress(data, *extra)
    finally:
        if case == "slow":
            cl.IbkrClient.BOOTSTRAP_READ_S = saved
    assert rc == 1 and "RESULT FAIL" in out
    assert p.read_bytes() == before                                # the real interlock is untouched
    if "clear_bootstrap" in rows:
        assert rows["clear_bootstrap"]["ok"] is False and rows["clear_bootstrap"]["cleared"] is False


def test_the_dress_clear_refuses_when_the_interlock_changes_during_the_run(tmp_path, dress, monkeypatch):
    from stock_agent.ibkr.client import IbkrClient

    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    real = IbkrClient.bootstrap_inventory

    async def meddle(self):
        got = await real(self)
        wil.write_state(p, wil.BOOTSTRAP, by="someone else")       # another writer mid-run
        return got
    monkeypatch.setattr(IbkrClient, "bootstrap_inventory", meddle)
    rc, out, rows = dress(data)
    assert rc == 1 and rows["clear_bootstrap"]["ok"] is False and _rec(p)["by"] == "someone else"


@pytest.mark.parametrize("case", ["position_after_clear", "expired", "other_endpoint", "other_build"])
def test_the_first_start_re_proves_the_clear_or_holds_for_good(tmp_path, dress, case, monkeypatch):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import stock

    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    rc, out, _rows = dress(data)
    assert rc == 0, out
    tweak = None
    if case == "position_after_clear":       # another client bought between the clear and the start
        tweak = lambda ib: ib.positions.append(Position("U0000001", stock("SPYX"), 1, 40.0))  # noqa: E731
    elif case == "expired":
        rec = json.loads(p.read_text())
        rec["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        p.write_text(json.dumps(rec))
    elif case == "other_build":
        monkeypatch.setattr(wil, "build_ids", lambda: {"producer_sha256": "0" * 64, "client_sha256": "0" * 64,
                                                       "interlock_sha256": "0" * 64})

    async def first_start():
        if case == "other_endpoint":
            ib, c = make()
            ib.now = datetime.now(timezone.utc)
            ib.positions = []
            c.settings = c.session.settings = dataclasses.replace(c.settings, port=4002)
            c.orders = SqliteOrderStore(data / DB)
            seen = _alerts(c)
            assert await c.connect()
        else:
            ib, c, seen = await _boot(data, tweak=tweak)
        try:
            assert c._interlock_hold and not c._interlock_armed
            assert _rec(p)["state"] == wil.HELD                     # not clearable in this release
            assert any(lvl == "critical" and "write interlock" in title for lvl, title, _b in seen)
        finally:
            await c.aclose()
            c.orders.close()
    run(first_start())
    rc, out, rows = dress(data)                                     # HELD is not bootstrap-eligible
    assert rc == 1 and rows["clear_bootstrap"]["ok"] is False and _rec(p)["state"] == wil.HELD


def test_writer_is_private_and_redacts_operator_text(tmp_path, monkeypatch):
    """Security S1B: unique O_EXCL|O_NOFOLLOW temp file, final file 0600, text redacted and
    capped before it reaches disk; the same writer serves the entry-freeze file."""
    import stat

    from stock_agent import logging_setup

    monkeypatch.setattr(logging_setup, "redact_text", lambda t, *a, **k: str(t).replace("SECRET0000", "[REDACTED]"))
    p = tmp_path / "x.write-interlock"
    (tmp_path / "x.write-interlock.tmp").symlink_to(tmp_path / "elsewhere")      # the old fixed name: ignored
    wil.write_state(p, wil.HELD, by="op SECRET0000", why="w" * 900)
    rec = _rec(p)
    assert rec["by"] == "op [REDACTED]" and len(rec["why"]) == 300
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and not (tmp_path / "elsewhere").exists()
    assert not [q for q in tmp_path.iterdir() if ".tmp-" in q.name]
    f = tmp_path / "x.entry-freeze"
    wil.write_freezes(f, {"probe_stop": "test"})
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


# ======================================== A1, 9 Dec 2026: a Gateway with Read-Only API on

def _read_only_gateway(ib, *, all_open_answers=True, legacy_connect=False):
    """The fake behaves like the real Gateway with Read-Only API on (tests/ibkr_mini_fake.py
    read_only_api). ``legacy_connect`` replays ab2e831's connect (readonly=False always)."""
    ib.read_only_api, ib.all_open_answers = True, all_open_answers
    if legacy_connect:
        orig = ib.connectAsync

        async def old(*a, **k):
            k["readonly"] = False
            return await orig(*a, **k)
        ib.connectAsync = old


def test_a1_read_only_gateway_the_dress_clear_then_the_first_start_arms(tmp_path, dress):
    """A1 as run on 9 Dec, on a fake whose order-information requests behave as the real
    read-only Gateway's did: the dress clear passes, the bot's start A re-proves and arms."""
    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    dress.holder["tweak"] = _read_only_gateway
    rc, out, rows = dress(data)
    assert rc == 0 and out.rstrip().endswith("RESULT PASS"), out
    ib = dress.holder["ib"]
    assert ib.readonly is True and rows["connect"]["ok"] is True
    assert "reqOpenOrders" not in ib.order_requests and "reqCompletedOrders" not in ib.order_requests
    assert ib.order_requests.count("reqAllOpenOrders") >= 3          # resync + inventory twice
    assert _rec(p)["state"] == wil.CLEARED and _rec(p)["inventory"]["open_orders"] == 0

    async def first_start():
        ib2, c, _seen = await _boot(data, tweak=_read_only_gateway)
        try:
            assert ib2.readonly is True and c.session.ready
            assert c._interlock_hold is None and c._interlock_armed
            assert "reqCompletedOrders" not in ib2.order_requests and not c._completed_known
            for reducing in (False, True):                       # the read_only marker still refuses all
                with pytest.raises(BrokerError, match="read-only"):
                    c.session.require_write("placeOrder", risk_reducing=reducing)
            assert ib2.placed == [] and ib2.cancelled == []
        finally:
            await c.aclose()
            c.orders.close()
    run(first_start())


def test_a1_the_deployed_connect_reproduces_the_live_failure(tmp_path, dress):
    """ab2e831 connected with readonly=False: ib_async sent reqOpenOrders and
    reqCompletedOrders, neither answered, and reqAllOpenOrders then timed out (live line)."""
    data = _epoch(tmp_path)
    before = (data / (DB + ".write-interlock")).read_bytes()
    dress.holder["tweak"] = lambda ib: _read_only_gateway(ib, legacy_connect=True)
    rc, out, rows = dress(data)
    assert rc != 0 and out.rstrip().endswith("RESULT FAIL")
    assert rows["connect"]["ok"] is False and rows["connect"]["ready"] is False
    assert rows["connect"]["status_reason"] == "resync failed (BrokerError timeout ibkr:reqAllOpenOrders)"
    assert (data / (DB + ".write-interlock")).read_bytes() == before


@pytest.mark.parametrize("marker", ["read_only\n", "write_enabled\n"])
def test_a_gateway_that_never_answers_open_orders_is_never_ready_or_cleared(tmp_path, dress, marker):
    """Stricter model (reqAllOpenOrders never answers in read-only mode): nothing passes
    falsely. The connection is not ready, nothing is cleared, no write is armed."""
    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    before = p.read_bytes()
    dress.holder["mode"].write_text(marker)
    dress.holder["tweak"] = lambda ib: _read_only_gateway(ib, all_open_answers=False)
    rc, out, rows = dress(data)
    assert rc != 0 and rows["connect"]["ok"] is False and "reqAllOpenOrders" in rows["connect"]["status_reason"]
    assert "clear_bootstrap" not in rows or rows["clear_bootstrap"].get("cleared") is not True
    assert p.read_bytes() == before


def test_a_write_enabled_marker_keeps_the_full_order_reads(tmp_path):
    """Phase B (write_enabled marker) is unchanged: ib_async's startup fetch and the
    completed-orders read both run, as on ab2e831."""
    async def go():
        Path(_MARKER["path"]).write_text("write_enabled\n")
        ib, c = make()
        try:
            assert await c.connect()
            assert ib.readonly is False
            assert ib.order_requests[:2] == ["reqOpenOrders", "reqCompletedOrders"]
            assert "reqAllOpenOrders" in ib.order_requests and ib.order_requests.count("reqCompletedOrders") == 2
        finally:
            await c.aclose()
    run(go())
