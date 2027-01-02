"""Risk condition on 2b9c4ad (31 Dec 2026): the two mutating operator verbs,
clear-bracket-freeze and clear-all-writes-hold, offline against the production store.

- The orders store comes from the real make_order_store (the _Conn class and the witness
  attach), in a synthetic temporary DATA_DIR, with a real provisioned witness file.
- A bot run (first process) sends one 1-share bracket on the fake Gateway, sees the parent
  fill, freezes entries with bracket_unprotected and stops cleanly (record CLEAN).
- hold-all-writes (the real operator verb) moves CLEAN to an all-writes HELD record.
- Each verb then runs through ibkr_operator.main in a new process-style client: a new
  store from make_order_store, a new fill journal, the same fake Gateway with every order
  write shadowed by the operator's guard. Durable state is read after a reopen of the
  store and the files.
- Test-side stamp (accepted by the lead): the conftest's CLEAN record carries no epoch_id /
  binding, so after the bot's clean stop both are stamped by the real wil.cas (as
  test_ibkr_rearm._held does). This is not the full init-orders-db / dress chain (that is
  proved in test_ibkr_install_chain).
Synthetic fixtures only (no real ids, accounts or prices)."""

from __future__ import annotations

import hashlib
import io
import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_agent import ibkr_operator as op
from stock_agent import stage2_pause
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests.test_ibkr_equity import _gateway_marker, make, skip_clock  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _fill_parent, _pause_action, _send, pdt_ready, run, s2  # noqa: F401

FREEZE = "the SPYX bracket is unknown: the stop's raw open-order row does not match the record read"
FREEZE_SHA = hashlib.sha256(FREEZE.encode()).hexdigest()


class Alerts:
    def __init__(self):
        self.outbox, self.sent = [], []

    def alert(self, severity, title, body, key=None, **kw):
        self.outbox.append((severity, title, body, key))
        return True

    async def flush(self, **_kw):
        self.sent += self.outbox
        n, self.outbox = len(self.outbox), []
        return n


class World:
    """The synthetic host: DATA_DIR (the epoch), its config, the fake Gateway."""

    def __init__(self, tmp_path, monkeypatch):
        from stock_agent.ibkr import entry_fence
        monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
        self.data = tmp_path / "data-ibkr-stage2-2027-01-04"
        (tmp_path / "data").mkdir()
        monkeypatch.setattr(stage2_pause, "ROOT", tmp_path)
        monkeypatch.setattr(stage2_pause, "ORDER_DB", op.ORDER_DB)
        monkeypatch.setattr(stage2_pause, "_stopped", lambda: None)
        self.monkeypatch = monkeypatch
        self.config = SimpleNamespace(DATA_DIR=str(self.data), BROKER="ibkr")
        self.alerts = Alerts()
        self.ib = None
        self.settings = None
        self.clients = []

    def store(self):
        from stock_agent.ibkr.orders_store import make_order_store
        return make_order_store(self.config)

    async def bot_run(self):
        """The first process: a bracket sent, its parent filled, entries frozen, a clean stop."""
        ib, c = make()
        self.ib = ib
        c.orders = self.store()
        wcfg = c.orders.s2_witness
        assert wcfg is not None and wcfg.path is not None and wcfg.path.is_file()       # a real witness file
        self.config.IBKR_STAGE2_WITNESS_FILE = str(wcfg.path)
        c.settings = c.session.settings = replace(c.settings, expected_regime="margin_no_borrow", entry_stage=2)
        self.settings = c.settings
        ib.positions = []
        assert await c.connect()
        await c.get_account()
        await c.entry_stage_action(by="operator", set_stage=2)
        ib.status_on_listing = True
        assert _pause_action(self.data, "install-hold", "--install-id", "test-install") == 0
        end = (stage2_pause._now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert _pause_action(self.data, "release", "--expires", end) == 0
        pdt_ready(c, ib, self.data, self.monkeypatch)
        c.reconcile_freeze_reason = lambda: None
        c.order_state_unknown_reason = lambda: None
        c.reconcile_symbol_block = lambda symbol, con_id=0: None
        await _send(c)
        _fill_parent(ib, c)
        assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PROTECTED
        c.freeze_entries("bracket_unprotected", FREEZE)
        c.freeze_entries("bracket_echo", "an unrelated freeze (test)")
        path = wil.interlock_path(c.orders)
        binding, epoch = c.bootstrap_binding(), c.orders.get_state(wil.EPOCH_KEY)
        await c.aclose()
        # The conftest's CLEAN record carries no epoch_id / binding; a host record from
        # init-orders-db + the dress clear does (proved end to end in test_ibkr_install_chain).
        # Stamp both by the real CAS, as tests/test_ibkr_rearm._held does.
        rec = wil.read_record(path)[0]
        rec = wil.cas(path, rec["nonce"], rec["state"], expect=rec["state"],
                      epoch_id=epoch)
        wil.cas(path, rec["nonce"], rec["state"], expect=rec["state"], binding=binding)
        c.orders.close()
        c.fills.close()

    def factory(self, config):
        from stock_agent.ibkr.client import IbkrClient
        from stock_agent.ibkr.fills import FillJournal
        from stock_agent.ibkr.orders_store import make_order_store
        assert config is self.config
        fills = FillJournal(self.data / "ibkr_fills.sqlite3")
        fills.our_client_id = self.settings.client_id
        c = IbkrClient(ib=self.ib, settings=self.settings, order_store=make_order_store(config),
                       fill_journal=fills, poll_s=0.01, clock=lambda: self.ib.now)
        c._bracket_confirm_s = 0.0
        skip_clock(c)
        self.clients.append(c)
        return c

    def main(self, *argv):
        out = io.StringIO()
        code = op.main(["--by", "operator", *argv], config=self.config, client_factory=self.factory,
                       alert_factory=lambda cfg: self.alerts, out=out)
        text = out.getvalue()
        return code, json.loads(text.strip().splitlines()[-1]) if text.strip() else None

    @property
    def ipath(self):
        return self.data / (op.ORDER_DB + ".write-interlock")


def _dump(path):
    import sqlite3
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return set(con.iterdump())
    finally:
        con.close()


def snapshot(w):
    """Every durable byte of the synthetic host, after a reopen: each regular file (the two
    sqlite DBs by their logical dump; their -wal / -shm and the lock file skipped) in
    DATA_DIR, the global pause directory and the witness file."""
    from stock_agent.ibkr.orders_store import make_order_store
    make_order_store(w.config).close()                       # the reopen the next process does
    got = {}
    roots = [w.data, w.data.parent / "data", Path(w.config.IBKR_STAGE2_WITNESS_FILE).parent]
    for root in roots:
        for f in sorted(root.rglob("*")):
            if not f.is_file() or f.name.endswith(("-wal", "-shm")) or f.name == op.LOCK_FILE:
                continue
            key = f"{root.name}/{f.relative_to(root)}"
            got[key] = _dump(f) if f.name.endswith(".sqlite3") else f.read_bytes()
    return got


def changed(a, b):
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def db_delta(a, b, name=op.ORDER_DB):
    k = next(k for k in a if k.endswith("/" + name))
    return sorted(b[k] - a[k]), sorted(a[k] - b[k])


class Crash(BaseException):
    """A process death at a chosen point (not an Exception: nothing in the verb catches it)."""


def _ready(tmp_path, monkeypatch, s2, *, host_shape=False):
    """The bot run, then hold-all-writes from CLEAN, then the Gateway's order writes guarded.
    ``host_shape``: the stop's OCA echo was never pinned (the host's shape after a restart;
    the column is emptied directly, as no start path leaves it empty on the fake)."""
    w = World(tmp_path, monkeypatch)
    run(w.bot_run())
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.CLEAN                                     # the clean stop
    code, body = w.main("hold-all-writes", "--reason", "emergency stop (test)")
    assert code == 0 and body["result"]["write_interlock"] == wil.HELD
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.HELD and wil.all_writes_held(rec) and rec["held_from"]["state"] == wil.CLEAN
    if host_shape:
        st = w.store()
        st._db.execute("UPDATE bracket_groups SET oca_seen=''")
        st.close()
    op.guard(w.ib)                                       # no order write from here on
    w.placed, w.cancelled, w.reserved = len(w.ib.placed), len(w.ib.cancelled), len(s2.calls["reserve"])
    stop = next(t for t in w.ib.trades() if t.order.orderRef == "sa-b-1-sl")
    raw = w.ib.wire_order(stop)
    from stock_agent.ibkr import bracket
    w.stop, w.stop_perm, w.digest = stop, int(stop.order.permId), bracket.oca_digest(raw.ocaType, raw.ocaGroup)
    return w


def _no_sends(w, s2):
    assert len(w.ib.placed) == w.placed and len(w.ib.cancelled) == w.cancelled       # nothing sent or cancelled
    assert len(s2.calls["reserve"]) == w.reserved                                    # no Stage 2 reservation


def _cbf(w, *extra, qty="1", stop="40.0", sha=FREEZE_SHA, pin=False):
    args = ["clear-bracket-freeze", "--proof", "independent readback (test)", "--freeze-sha256", sha,
            "--symbol", "SPYX", "--qty", qty, "--stop-price", stop, *extra]
    if pin:
        args += ["--stop-perm", str(w.stop_perm), "--oca-digest", w.digest]
    return w.main(*args)


def _group(w):
    st = w.store()
    try:
        (g,) = st.bracket_groups()
        return g
    finally:
        st.close()


def _freeze_audit(w):
    return wil.read_freeze_audit(wil.freeze_path(SimpleNamespace(persistent=True,
                                                                  _hw=Path(str(w.data / op.ORDER_DB) + ".hw"))))


def _fpath(w):
    return w.data / (op.ORDER_DB + ".entry-freeze")


def _writes(monkeypatch):
    """Every audit / freeze file write, in order: (file name, the states it carries)."""
    seen = []
    real_w, real_f = wil._write, wil.write_freezes

    def write(path, body):
        if isinstance(body, list):
            seen.append((Path(path).name, [r.get("state") for r in body]))
        return real_w(path, body)

    def freezes(path, frozen):
        seen.append((Path(path).name, sorted(frozen)))
        return real_f(path, frozen)
    monkeypatch.setattr(wil, "_write", write)
    monkeypatch.setattr(wil, "write_freezes", freezes)
    return seen


FREEZE_FILES = [f"data-ibkr-stage2-2027-01-04/{op.ORDER_DB}.entry-freeze",
                f"data-ibkr-stage2-2027-01-04/{op.ORDER_DB}.entry-freeze-audit"]


# --- clear-bracket-freeze ---------------------------------------------------------------


@pytest.mark.parametrize("host_shape", [False, True])
def test_cbf_pass_clears_that_key_alone_and_keeps_every_write_held(tmp_path, monkeypatch, s2, host_shape):
    w = _ready(tmp_path, monkeypatch, s2, host_shape=host_shape)
    before = snapshot(w)
    sha = wil.file_sha256(w.ipath)
    seen = _writes(monkeypatch)
    code, body = _cbf(w, pin=host_shape)
    assert code == 0 and body["result"]["cleared"] == ["bracket_unprotected"] and body["result"]["admission"] == "held"
    after = snapshot(w)                                                   # after a reopen
    assert changed(before, after) == sorted(FREEZE_FILES + ([f"data-ibkr-stage2-2027-01-04/{op.ORDER_DB}"]
                                                            if host_shape else []))
    assert set(wil.read_freezes(_fpath(w))) == {"bracket_echo"}           # that key alone is gone
    assert [x for x in seen if x[0].endswith("-audit")] == [(f"{op.ORDER_DB}.entry-freeze-audit", ["clearing"]),
                                                            (f"{op.ORDER_DB}.entry-freeze-audit", ["cleared"])]
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["cleared"]
    assert _group(w)["oca_seen"] == w.digest                              # the pin (set once)
    if host_shape:
        added, removed = db_delta(before, after)
        assert len(added) == len(removed) == 1 and w.digest in added[0] and w.digest not in removed[0]
        st = w.store()
        st.bracket_set_oca("sa-b-1", "oca:0000000000000000")             # set once: a second pin is a no-op
        st.close()
        assert _group(w)["oca_seen"] == w.digest
    assert wil.file_sha256(w.ipath) == sha                                # the HELD record: byte for byte
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.HELD and wil.all_writes_held(rec)          # admission still held
    _no_sends(w, s2)


@pytest.mark.parametrize("case", ["parent_id_0", "sha", "qty", "stop", "stale_stop", "wrong_digest", "unknown_at_check"])
def test_cbf_refusals_change_exactly_what_is_stated(tmp_path, monkeypatch, s2, case):
    """Host shape (never pinned, --stop-perm / --oca-digest given). Observed: parentId 0 (the
    connection is not reconciled), a wrong sha, wrong qty / stop and a moved broker stop (the
    echo no longer matches its send record) all refuse: nothing durable changes, and so does
    a wrong --oca-digest. Detached-parent fix (31 Dec 2026, Security 2.2): the OCA pin is
    written only after every check, so a refusal at the fresh protection check (the check
    returns UNKNOWN; injected, as a broker read cannot change between the two on the fake)
    also leaves nothing durable (it used to leave exactly the pin). An account row of 2
    shares was tried too: the start's reconcile refuses it first."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    kw = {}
    if case == "parent_id_0":
        w.ib.wire_order(w.stop).parentId = 0                               # a fully detached echo
    elif case == "sha":
        kw["sha"] = hashlib.sha256(b"other").hexdigest()
    elif case == "qty":
        kw["qty"] = "2"
    elif case == "stop":
        kw["stop"] = "39.5"
    elif case == "stale_stop":
        w.ib.wire_order(w.stop).auxPrice = 39.5                           # the broker's stop moved
    elif case == "wrong_digest":
        w.digest = "oca:" + "0" * 16                                      # --oca-digest is not the echo
    else:
        from stock_agent.ibkr import bracket
        from stock_agent.ibkr.client import IbkrClient

        async def unknown(self, g, **kw):                 # the fresh check after the pin says UNKNOWN
            return bracket.Protection.UNKNOWN, "test: the echo is not attached"
        monkeypatch.setattr(IbkrClient, "_group_protection", unknown)                                    # the account row is not 1 share
    before = snapshot(w)
    code, body = _cbf(w, pin=True, **kw)
    assert code == 1 and "clear-bracket-freeze" in body["error"]
    after = snapshot(w)
    assert changed(before, after) == []                                  # no pre-refusal pin (Security 2.2)
    assert _group(w)["oca_seen"] == ""
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w)) and _freeze_audit(w) == ([], None)
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.HELD and wil.all_writes_held(rec)
    _no_sends(w, s2)


def test_cbf_crash_in_the_check_writes_no_pin_then_a_retry(tmp_path, monkeypatch, s2):
    """Detached-parent fix (31 Dec 2026): the check now runs before the pin, so a crash in it
    leaves nothing durable (it used to leave the pin alone); the retry pins once and clears."""
    w = _ready(tmp_path, monkeypatch, s2, host_shape=True)
    from stock_agent.ibkr.client import IbkrClient
    real = IbkrClient._group_protection

    async def crash(self, g, **kw):
        raise Crash()
    monkeypatch.setattr(IbkrClient, "_group_protection", crash)
    before = snapshot(w)
    with pytest.raises(Crash):
        _cbf(w, pin=True)
    monkeypatch.setattr(IbkrClient, "_group_protection", real)
    after = snapshot(w)
    assert changed(before, after) == []                                 # nothing, not even the pin
    assert _group(w)["oca_seen"] == ""
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w)) and _freeze_audit(w) == ([], None)
    code, body = _cbf(w, pin=True)                         # the retry: verified, then pinned once
    assert code == 0 and body["result"]["cleared"] == ["bracket_unprotected"]
    assert _group(w)["oca_seen"] == w.digest
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["cleared"]
    _no_sends(w, s2)


def test_cbf_crash_between_the_clearing_audit_and_the_freeze_rewrite(tmp_path, monkeypatch, s2):
    w = _ready(tmp_path, monkeypatch, s2)
    real = wil.write_freezes

    def crash(path, frozen):
        raise Crash()
    monkeypatch.setattr(wil, "write_freezes", crash)
    with pytest.raises(Crash):
        _cbf(w)
    monkeypatch.setattr(wil, "write_freezes", real)
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["clearing"]
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w))
    c = w.factory(w.config)                                 # what the next start loads
    c._load_entry_freezes()
    assert {"bracket_unprotected", "entry_freeze_clear_unfinished"} <= set(c.session.entry_blocks)
    c.orders.close()
    c.fills.close()
    code, _body = _cbf(w, sha=hashlib.sha256(b"other").hexdigest())
    assert code == 1                                        # never another text over the open record
    code, body = _cbf(w)                                    # the full retry resolves it
    assert code == 0 and body["result"]["cleared"] == ["bracket_unprotected"]
    assert [r["state"] for r in _freeze_audit(w)[0]] == ["resolved", "cleared"]
    assert set(wil.read_freezes(_fpath(w))) == {"bracket_echo"}
    _no_sends(w, s2)


# --- clear-all-writes-hold --------------------------------------------------------------


def _readback(w, tmp_path):
    """The independent whole-account readback, as the operator's JSON file (0600, outside
    DATA_DIR), from its own client on the same fake broker."""
    async def go():
        c = w.factory(w.config)
        try:
            await c._started()
            inv, _read, why = await c.rearm_inventory()
            assert why is None
            return inv
        finally:
            await c.aclose()
            c.orders.close()
            c.fills.close()
    inv = json.loads(json.dumps(run(go())))
    f = tmp_path / "readback.json"
    f.write_text(json.dumps(inv))
    os.chmod(f, 0o600)
    return f, inv


def _cawh(w, rb, sha=None):
    return w.main("clear-all-writes-hold", "--proof", "independent readback (test)", "--readback", str(rb),
                  "--interlock-sha256", sha or wil.file_sha256(w.ipath))


def _rearm_audit(w):
    return [r["state"] for r in wil.read_rearm_audit(w.ipath)[0]]


def _start(w):
    """A simulated engine start on the durable files: a new engine client, its connect (the
    real reconcile) and the reconciled admission. Returns (record, entry blocks)."""
    async def go():
        c = w.factory(w.config)
        c.rearm_consumer = True                     # the engine's client
        await c.connect()
        pending = c._on_reconciled_admission(c.session.connection_generation)
        if pending is not None:
            await pending
        rec = wil.read_record(w.ipath)[0]
        blocks = dict(c.session.entry_blocks)
        armed = c._interlock_armed
        await c.aclose()
        c.orders.close()
        c.fills.close()
        return rec, blocks, armed
    return run(go())


def _cleared(tmp_path, monkeypatch, s2):
    """_ready, then the bracket freeze cleared by its verb (the re-arm refuses an open one)."""
    w = _ready(tmp_path, monkeypatch, s2)
    assert _cbf(w)[0] == 0
    return w


def test_cawh_pass_then_the_start_admits_once_and_only_once(tmp_path, monkeypatch, s2):
    w = _cleared(tmp_path, monkeypatch, s2)
    held = wil.read_record(w.ipath)[0]
    rb, _inv = _readback(w, tmp_path)
    before = snapshot(w)
    code, body = _cawh(w, rb)
    assert code == 0 and body["result"]["state"] == wil.REARMED and body["result"]["admission"] == "held"
    after = snapshot(w)                                                   # after a reopen
    E = "data-ibkr-stage2-2027-01-04/"
    assert changed(before, after) == sorted([E + f"{op.ORDER_DB}.entry-freeze", E + f"{op.ORDER_DB}.write-interlock",
                                             E + f"{op.ORDER_DB}.write-interlock-rearm-audit"])
    assert _rearm_audit(w) == ["rearmed"]
    assert set(wil.read_freezes(_fpath(w))) == {"bracket_echo", "rearm_admission"}
    rec = wil.read_record(w.ipath)[0]
    tok = rec["rearm"]["token_id"]
    assert rec["state"] == wil.REARMED and rec["rearm"]["from_nonce"] == held["nonce"]       # the CAS result
    assert rec["rearmed_from"]["nonce"] == held["nonce"] and tok not in (rec.get("rearm_spent") or [])
    assert _group(w)["oca_seen"].startswith("oca:")                                         # the pin kept
    rec1, blocks, armed = _start(w)                                       # the first start: admitted
    assert armed and rec1["rearm_origin"] == tok and tok in rec1["rearm_spent"]
    assert "rearm_admission" in blocks and "bracket_echo" in blocks       # RUNNING is not entry admission
    rec2 = wil.read_record(w.ipath)[0]                                    # by design a re-armed run
    assert rec2["state"] == wil.HELD and wil.all_writes_held(rec2)        # closes back to all-writes HELD
    assert rec2["rearm_spent"].count(tok) == 1
    rec3, blocks, armed = _start(w)                                       # the second start: no admission
    assert not armed and rec3["state"] == wil.HELD and wil.all_writes_held(rec3)
    assert rec3["rearm_spent"].count(tok) == 1 and "rearm_admission" in blocks
    _no_sends(w, s2)


@pytest.mark.parametrize("case", ["sha", "readback", "witness", "rearm_audit_open", "freeze_audit_open",
                                  ])
def test_cawh_refusals_change_nothing_durable(tmp_path, monkeypatch, s2, case):
    w = _cleared(tmp_path, monkeypatch, s2)
    rb, inv = _readback(w, tmp_path)
    sha = None
    if case == "sha":
        sha = hashlib.sha256(b"other").hexdigest()
    elif case == "readback":
        inv["positions"][0]["qty"] = "2"                                  # unequal to the broker read
        rb.write_text(json.dumps(inv))
    elif case == "witness":
        wf = Path(w.config.IBKR_STAGE2_WITNESS_FILE)
        wf.write_bytes(wf.read_bytes() + b"x")                            # not intact
    elif case == "rearm_audit_open":
        wil._write(wil.rearm_audit_path(w.ipath), [{"state": "rearming", "at": "x"}])
    elif case == "freeze_audit_open":
        ap = Path(str(_fpath(w)) + "-audit")
        wil._write(ap, [{**wil.read_freeze_audit(_fpath(w))[0][0], "state": "clearing"}])
    before = snapshot(w)
    code, body = _cawh(w, rb, sha=sha)
    assert code == 1 and "clear-all-writes-hold" in body["error"]
    assert changed(before, snapshot(w)) == []                             # nothing durable changes
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.HELD and wil.all_writes_held(rec)
    _no_sends(w, s2)


def test_cawh_keeps_an_open_entry_freeze_and_binds_it(tmp_path, monkeypatch, s2):
    """Observed design (the verb's docstring: entry freezes are untouched): an open
    bracket_unprotected freeze does not refuse the re-arm; it stays, beside rearm_admission,
    and the token binds the freezes as they are (freezes_sha256)."""
    w = _ready(tmp_path, monkeypatch, s2)
    rb, _inv = _readback(w, tmp_path)
    code, body = _cawh(w, rb)
    assert code == 0 and body["result"]["admission"] == "held"
    assert set(wil.read_freezes(_fpath(w))) == {"bracket_unprotected", "bracket_echo", "rearm_admission"}
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.REARMED and rec["rearm"]["freezes_sha256"] == wil.freeze_state(_fpath(w))[0]
    rec1, blocks, armed = _start(w)                       # a start in that state: entries still held
    assert armed and rec1["state"] == wil.RUNNING
    assert {"bracket_unprotected", "rearm_admission"} <= set(blocks)
    assert "bracket_unprotected" in wil.read_freezes(_fpath(w))
    _no_sends(w, s2)


def test_cawh_malformed_freeze_file_refuses_after_the_audit_write_KNOWN_GAP(tmp_path, monkeypatch, s2):
    # KNOWN GAP: the pre-check (wil.freeze_state) hashes without parsing; fixed in Track B.
    w = _cleared(tmp_path, monkeypatch, s2)
    rb, _inv = _readback(w, tmp_path)
    _fpath(w).write_bytes(b"{not json")
    before = snapshot(w)
    raw = w.ipath.read_bytes()
    code, body = _cawh(w, rb)
    assert code == 1
    assert body["error"] == ("BrokerError: Alpaca : guard: clear-all-writes-hold refused: the interlock "
                             "compare-and-clear failed (JSONDecodeError); the audit says refused and writes "
                             "stay held; nothing changed")
    assert changed(before, snapshot(w)) == [f"data-ibkr-stage2-2027-01-04/{op.ORDER_DB}.write-interlock-rearm-audit"]
    (row,) = wil.read_rearm_audit(w.ipath)[0]                             # one new row
    assert row["state"] == "refused" and row["cause"] == "JSONDecodeError"
    assert w.ipath.read_bytes() == raw and _fpath(w).read_bytes() == b"{not json"
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.HELD and wil.all_writes_held(rec)
    _no_sends(w, s2)


def test_cawh_crash_after_the_audit_before_the_cas(tmp_path, monkeypatch, s2):
    w = _cleared(tmp_path, monkeypatch, s2)
    rb, _inv = _readback(w, tmp_path)
    real = wil.issue_rearm

    def crash(*a, **k):
        raise Crash()
    monkeypatch.setattr(wil, "issue_rearm", crash)
    with pytest.raises(Crash):
        _cawh(w, rb)
    monkeypatch.setattr(wil, "issue_rearm", real)
    assert _rearm_audit(w) == ["rearming"]
    rec = wil.read_record(w.ipath)[0]
    assert rec["state"] == wil.HELD and wil.all_writes_held(rec)
    assert "rearm_admission" in wil.read_freezes(_fpath(w))
    before = snapshot(w)
    code, body = _cawh(w, rb)                                             # the next attempt refuses
    assert code == 1 and "did not finish" in body["error"]
    assert changed(before, snapshot(w)) == []
    _rec, _blocks, armed = _start(w)                                      # and the start holds
    assert not armed and wil.read_record(w.ipath)[0]["state"] == wil.HELD
    _no_sends(w, s2)


def test_cawh_crash_after_the_cas_before_the_audit_closes(tmp_path, monkeypatch, s2):
    w = _cleared(tmp_path, monkeypatch, s2)
    rb, _inv = _readback(w, tmp_path)
    real_issue = wil.issue_rearm

    def issue(*a, **k):
        real_issue(*a, **k)
        raise Crash()
    monkeypatch.setattr(wil, "issue_rearm", issue)
    with pytest.raises(Crash):
        _cawh(w, rb)
    monkeypatch.setattr(wil, "issue_rearm", real_issue)
    assert _rearm_audit(w) == ["rearming"] and wil.read_record(w.ipath)[0]["state"] == wil.REARMED
    before = snapshot(w)
    code, body = _cawh(w, rb)                                             # the next attempt refuses
    assert code == 1 and "clear-all-writes-hold" in body["error"]
    assert changed(before, snapshot(w)) == []
    _rec, _blocks, armed = _start(w)                                      # the start holds HELD
    rec = wil.read_record(w.ipath)[0]
    assert not armed and rec["state"] == wil.HELD and wil.all_writes_held(rec)
    _no_sends(w, s2)
