"""Lead 28 Dec (owner order, live install): the fresh-install operator chain, end to end,
through the real entry points, in live shape (IBKR_ALLOW_LIVE true, a U-prefixed synthetic
account, the live port, cash regime), on the mini fake gateway.

Every operator verb goes through stock_agent.ibkr_operator.main, the bootstrap clear through
the real scripts/ibkr_dress_rehearsal.py --clear-bootstrap, and the bot's starts through the
client's own connect / graceful close with the REAL admission (no admission shim), the real
write interlock, the real rollback witness and the real envelope (only the key comes from the
synthetic per-mode key seam, mode_pin.KEY_PROVIDER, as in every test).

The order the code accepts on a fresh install (the runbook's order):
init-orders-db -> dress --clear-bootstrap (read-only Gateway) -> start A -> graceful stop
(CLEAN) -> set-envelope -> provision-stage2-witness -> Gateway write-enabled -> set-stage 2
-> start B. Synthetic data only (U0000001).
"""

from __future__ import annotations

import dataclasses
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.broker import BrokerError
from stock_agent.ibkr import mode_pin, stage2_witness
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.test_ibkr_bootstrap_interlock import _read_only_gateway, dress  # noqa: F401
from tests.test_ibkr_entry_fence import _alerts, _production_defaults
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, make, run  # noqa: F401

pytestmark = [pytest.mark.real_interlock, pytest.mark.real_s2_witness, pytest.mark.real_admission]
DB = op.ORDER_DB


@pytest.fixture(autouse=True)
def _production(monkeypatch):
    """A fresh DB is the production one: durable stage 1, no envelope, stage cap 2."""
    _production_defaults(monkeypatch)


# The live spend proof's settled date must be today in both UTC and New York (Risk, 29 Dec
# 2026): the tests that need a permit run at a fixed weekday midday UTC, not the wall clock.
MIDDAY = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)


class Ops:
    """The operator's shell: one DATA_DIR, the witness path, the live-shaped settings."""

    def __init__(self, tmp_path, name="data"):
        self.data = tmp_path / name
        self.data.mkdir()
        wdir = tmp_path / "witness"
        wdir.mkdir(mode=0o700)
        wdir.chmod(0o700)
        self.config = SimpleNamespace(DATA_DIR=self.data, BROKER="ibkr",
                                      IBKR_STAGE2_WITNESS_FILE=str(wdir / "stage2.witness"))
        self.lock = self.data / (DB + ".write-interlock")
        self.now: datetime | None = None   # None: real time; MIDDAY for a spend-proof permit
        self.clients: list = []
        self.sent: list = []

    def settings(self, _config=None):
        s = make()[1].settings
        assert s.allow_live is True and s.account == LIVE and s.port == mode_pin.LIVE_PORT   # live shape
        return dataclasses.replace(s, expected_regime="margin_no_borrow", entry_stage=2)

    def _client(self, config, *, tweak=None):
        ib, c = make()
        ib.now = self.now or datetime.now(timezone.utc)
        c.clock = lambda: ib.now
        ib.positions = []
        if tweak:
            tweak(ib)
        c.orders = stage2_witness.attach(SqliteOrderStore(self.data / DB), config)
        c.settings = c.session.settings = self.settings(config)
        self.clients.append((ib, c))
        return c

    def factory(self, config):
        return self._client(config)

    def _alert_factory(self, _cfg):
        ops = self

        class A:
            def alert(self, severity, title, body, key=None, **kw):
                ops.sent.append((severity, title, body))
                return True

            async def flush(self, **_kw):
                return 0
        return A()

    def __call__(self, *argv):
        out = io.StringIO()
        code = op.main(["--by", "operator", *argv], config=self.config, client_factory=self.factory,
                       alert_factory=self._alert_factory, settings_factory=self.settings, out=out)
        text = out.getvalue()
        assert LIVE not in text                                     # no account id printed
        return code, json.loads(text.strip().splitlines()[-1]) if text.strip() else None

    def state(self):
        return wil.read_record(self.lock)[0]

    def gaps(self):
        return wil.never_admitted(self.data / DB, self.state())

    def start(self, marker, then=None):
        """The bot's start on this DATA_DIR (connect = the real arm + admission), on the
        Gateway mode marker the operator has set; ``then(c)`` runs on that same loop."""
        Path(_MARKER["path"]).write_text(marker)

        async def go():
            c = self._client(self.config, tweak=_read_only_gateway if marker == "read_only\n" else None)
            seen = _alerts(c)
            await c.connect()
            if then is not None:
                try:
                    await then(c)
                finally:
                    await c.aclose()
                    c.orders.close()
            return c, seen
        return run(go())

    def stop(self, c):
        async def go():
            await c.aclose()
            c.orders.close()
        run(go())


def _to_clean(ops, dress):  # noqa: F811
    """init-orders-db -> refused set-envelope -> dress clear -> start A -> graceful stop."""
    code, body = ops("init-orders-db")
    assert code == 0, body
    rec = ops.state()
    assert rec["state"] == wil.BOOTSTRAP and rec["init_complete"] is True

    # the order the lead first ruled (envelope before the clear) refuses, changing nothing
    before = ops.lock.read_bytes()
    code, body = ops("set-envelope", "--step", "1", "--regime", "margin_no_borrow")
    assert code == 1 and "set-envelope refused: the write interlock is bootstrap_unproven" in body["error"]
    code, body = ops("provision-stage2-witness")
    assert code != 0 and body["ok"] is False
    assert ops.lock.read_bytes() == before and not Path(ops.config.IBKR_STAGE2_WITNESS_FILE).exists()

    # dress --clear-bootstrap on the read-only Gateway: CLEARED, the 45 min clock starts
    dress.holder["tweak"] = _read_only_gateway
    rc, out, _rows = dress(ops.data)
    assert rc == 0 and out.rstrip().endswith("RESULT PASS"), out
    cleared = ops.state()
    assert cleared["state"] == wil.CLEARED
    clock = (cleared["cleared_at"], cleared["expires_at"])

    # start A: read-only, paused; the real admission arms RUNNING with no envelope and no key read
    c, _seen = ops.start("read_only\n")
    assert c._interlock_armed and c._interlock_hold is None and ops.state()["state"] == wil.RUNNING
    with pytest.raises(BrokerError, match="read-only"):
        c.session.require_write("placeOrder", risk_reducing=False)
    assert c.orders.fence_state()["envelope"] is None
    ops.stop(c)
    rec = ops.state()
    assert rec["state"] == wil.CLEAN and (rec["cleared_at"], rec["expires_at"]) == clock
    return clock


def test_fresh_live_install_chain_through_the_real_entry_points(tmp_path, dress):  # noqa: F811
    ops = Ops(tmp_path)
    ops.now = MIDDAY
    clock = _to_clean(ops, dress)

    # offline verbs on CLEAN: the step 1 cash envelope, then the witness bound to it
    code, body = ops("set-envelope", "--step", "1", "--regime", "margin_no_borrow")
    assert code == 0, body
    assert body["result"]["before_sha256"] == "none"
    assert "Stage 2 envelope set to step 1: 1250 USD per order, 5000 USD per day" in body["alert"]
    assert "first entry 500 USD" in body["alert"]
    env = ops.factory(ops.config).orders.fence_state()["envelope"]
    assert env["account_mode"] == "live" and env["account_regime"] == "margin_no_borrow" and env["endpoint_port"] == 4001
    code, body = ops("provision-stage2-witness")
    assert code == 0 and body["ok"] is True, body
    assert Path(ops.config.IBKR_STAGE2_WITNESS_FILE).is_file()
    assert ops.gaps() == [] and ops.state()["state"] == wil.CLEAN       # start B's admission still open

    # Gateway to write mode FIRST, then set-stage 2 (it connects and runs admission B itself)
    Path(_MARKER["path"]).write_text("write_enabled\n")
    code, body = ops("set-stage", "2")
    assert code == 0, body
    assert body["alert"] == "IBKR operator (operator): durable entry stage set to 2 (an unused probe ticket is revoked)"
    rec = ops.state()
    assert rec["state"] == wil.CLEAN and (rec["cleared_at"], rec["expires_at"]) == clock   # restored, not renewed
    assert rec.get("proof_started") is None and ops.gaps() == []
    code, body = ops("status")                                           # the runbook's read-back
    assert code == 0 and body["result"]["write_interlock"]["state"] == "clean"
    assert body["result"]["write_interlock"]["held"] is None and body["result"]["durable"]["stage"] == 2
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in ops.clients)

    # start B: write-enabled; one admission from CLEAN arms RUNNING; Stage 2 is on at step 1
    async def start_b(c):
        assert c._interlock_armed and c._interlock_hold is None and ops.state()["state"] == wil.RUNNING
        assert c._armed_from == wil.CLEAN
        assert c.orders.fence_state()["stage"] == 2 and c.stage2_enabled() is True
        e = c.stage2_envelope()
        assert e.step == 1 and e.first_entry_usd == 500 and e.max_order_usd == 1250 and e.max_parent_qty == 1
        await c.get_account()                                            # this connection's permit
        assert c.mode_pin_reason(e) is None                              # the keyed live/cash/4001 binding
        c._order_gate("submit")                                          # the interlock admits a write
        c.session.require_write("placeOrder", risk_reducing=False)       # the write-enabled Gateway too
    ops.start("write_enabled\n", then=start_b)
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in ops.clients)
    assert ops.state()["state"] == wil.CLEAN


def test_set_stage_2_on_the_read_only_gateway_burns_the_epoch_to_held(tmp_path, dress):  # noqa: F811
    """The runbook's hard stop, as built on 8fbbb7b: set-stage 2 before the Gateway write
    switch connects, its admission from CLEAN begins the proof and fails on the read-only
    mode, and the CAS writes a durable HELD (not tool-clearable in this release) while the
    verb itself still reports the stage change. Start B on the write-enabled Gateway then
    stays held. The Gateway write switch therefore comes BEFORE set-stage 2.
    Lead 28 Dec, NAMED FOLLOW-UP #1 (next release): set-stage 2 refuses before connecting
    unless the health marker says write_enabled, and exits non-zero unless the record is
    CLEAN afterwards; this test then flips to assert the refusal."""
    ops = Ops(tmp_path)
    _to_clean(ops, dress)
    assert ops("set-envelope", "--step", "1", "--regime", "margin_no_borrow")[0] == 0
    assert ops("provision-stage2-witness")[0] == 0

    Path(_MARKER["path"]).write_text("read_only\n")
    code, body = ops("set-stage", "2")
    rec = ops.state()
    assert rec["state"] == wil.HELD and "bot start B needs write mode now" in rec["why"]
    assert code == 0 and ops.factory(ops.config).orders.fence_state()["stage"] == 2, body
    code, body = ops("status")                                           # exit 0 is not trusted: read back
    assert code == 0 and body["result"]["write_interlock"]["state"] == "held_unproven"
    assert "never finished (hard stop): not retryable" in body["result"]["write_interlock"]["held"]
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in ops.clients)

    async def start_b(c):
        assert not c._interlock_armed and c._interlock_hold
        with pytest.raises(BrokerError, match="write interlock"):
            c._order_gate("submit")
    ops.start("write_enabled\n", then=start_b)
    assert ops.state()["state"] == wil.HELD


def test_start_b_after_the_45_minutes_never_arms_and_needs_a_fresh_epoch(tmp_path, dress):  # noqa: F811
    """The clock runs from the dress clear and is never renewed: a start B after it ran out
    (the record's own clear times moved back 46 min, every other field as written) never
    arms and the CAS writes a durable HELD (not tool-clearable in this release): a lapse
    needs a fresh init-orders-db and a new dress clear."""
    from datetime import timedelta

    ops = Ops(tmp_path)
    _to_clean(ops, dress)
    assert ops("set-envelope", "--step", "1", "--regime", "margin_no_borrow")[0] == 0
    assert ops("provision-stage2-witness")[0] == 0
    Path(_MARKER["path"]).write_text("write_enabled\n")
    assert ops("set-stage", "2")[0] == 0
    rec = ops.state()
    assert rec["state"] == wil.CLEAN
    t0 = datetime.now(timezone.utc) - timedelta(minutes=46)
    fields = {k: v for k, v in rec.items() if k not in ("state", "nonce", "at", "updated_at", "written_at")}
    fields.update(cleared_at=t0.isoformat(), expires_at=(t0 + timedelta(seconds=wil.CLEAR_TTL_S)).isoformat())
    wil.write_state(ops.lock, wil.CLEAN, **fields)
    assert wil.provenance_expired(ops.state(), datetime.now(timezone.utc))

    async def start_b(c):
        assert not c._interlock_armed and c._interlock_hold
        with pytest.raises(BrokerError, match="write interlock"):
            c._order_gate("submit")
    ops.start("write_enabled\n", then=start_b)
    rec = ops.state()
    assert rec["state"] == wil.HELD and "45 min from the clear, not renewable" in rec["why"]


# --- lead 28 Dec (launch blocker): the observer's gate proof on a fresh start B from CLEAN ---

def _observer_ledger(ops, tmp_path, monkeypatch):
    """The pinned stage2_observer._read_ledger(..., need_gate=True), unchanged, on this epoch
    (read-only containment modelled as the observer tests do; no mount syscall)."""
    import os

    from stock_agent.ibkr import stage2_observer as obs
    monkeypatch.setattr(obs, "ROOT", tmp_path)
    monkeypatch.setattr(obs.os, "statvfs", lambda _p: SimpleNamespace(f_flag=os.ST_RDONLY))
    scope = obs.Scope(epoch=ops.data, head="0" * 40, caps="caps", account=LIVE, bot_client=1, regime="margin_no_borrow")
    if ops.now is not None:                 # the observer's gate freshness clock follows the pin
        pinned = ops.now

        class _Pinned(datetime):
            @classmethod
            def now(cls, tz=None):
                return pinned.astimezone(tz) if tz is not None else pinned
        monkeypatch.setattr(obs, "datetime", _Pinned)
    return obs._read_ledger(scope, ops.now or datetime.now(timezone.utc), need_gate=True)


def _named_chain_to_stage2(tmp_path, dress, monkeypatch, capsys, now=None):  # noqa: F811
    """The runbook chain on a named Stage 2 epoch with the real install hold, up to set-stage 2."""
    from stock_agent import stage2_pause as pause

    (tmp_path / "data").mkdir()
    ops = Ops(tmp_path, name="data-ibkr-stage2-2027-01-04")
    ops.now = now
    monkeypatch.setattr(pause, "ROOT", tmp_path)
    monkeypatch.setattr(pause, "_stopped", lambda: None)
    code, body = ops("init-orders-db")
    assert code == 0, body
    assert pause.main(["--epoch", str(ops.data), "--by", "operator", "install-hold", "--install-id", "reviewed-install"],
                      config=SimpleNamespace(BROKER="ibkr", DATA_DIR=ops.data, IBKR_ENTRY_STAGE="2")) == 0
    capsys.readouterr()
    dress.holder["tweak"] = _read_only_gateway
    rc, out, _rows = dress(ops.data)
    assert rc == 0 and out.rstrip().endswith("RESULT PASS"), out
    c, _seen = ops.start("read_only\n")
    assert c._interlock_armed
    ops.stop(c)
    assert ops.state()["state"] == wil.CLEAN
    assert ops("set-envelope", "--step", "1", "--regime", "margin_no_borrow")[0] == 0
    assert ops("provision-stage2-witness")[0] == 0
    Path(_MARKER["path"]).write_text("write_enabled\n")
    assert ops("set-stage", "2")[0] == 0
    return ops


def test_a_fresh_start_b_from_clean_publishes_a_real_reconciled_the_observer_accepts(tmp_path, dress, monkeypatch,
                                                                                    capsys):  # noqa: F811
    """Before the fix the first resync's reconcile ran before arming (nothing published),
    arming published "armed", and the heartbeat only refreshed it: the pinned observer's
    gate proof never passed until a reconnect. Now the armed writer publishes the real
    positive result of the armed generation right after "armed"; heartbeats then only
    refresh it, and the unchanged _read_ledger(need_gate=True) passes on fresh evidence."""
    from datetime import timedelta

    from stock_agent.ibkr import reconcile_gate as rg
    ops = _named_chain_to_stage2(tmp_path, dress, monkeypatch, capsys, now=MIDDAY)

    async def start_b(c):
        assert c._interlock_armed and c._armed_from == wil.CLEAN and c._stage2_on()
        gen = c.session.connection_generation
        st = rg.read_status(ops.data / DB)
        s, ev = st["status"], st["events"]
        assert [e["event"] for e in ev["events"]][-2:] == ["armed", "reconciled"]
        assert s["event"] == "reconciled" and s["generation"] == s["reconciled_generation"] == gen
        assert (s["connected"], s["upstream_lost"], s["freeze_class"]) == (True, False, "none")
        assert s["writer"] == ops.state()["owner"] and s["nonce"] == ops.state()["nonce"] == c._interlock_nonce
        await c.get_account()             # the bot's first proven account refresh (loss latch baseline)
        gate = _observer_ledger(ops, tmp_path, monkeypatch).gate
        assert gate is not None and gate.seq == s["seq"]
        # a long idle wait: heartbeats refresh the same true event, the tail never changes
        t = {"now": ops.now or datetime.now(timezone.utc)}
        c._clock = lambda: t["now"]
        for _ in range(12):
            t["now"] += timedelta(seconds=c.GATE_HEARTBEAT_S)
            c._gate_heartbeat()
        later = rg.read_status(ops.data / DB)
        assert later["events"] == ev and later["status"]["seq"] == s["seq"] and later["status"]["event"] == "reconciled"
        assert later["status"]["heartbeat_at"] == t["now"].isoformat()
    ops.start("write_enabled\n", then=start_b)
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in ops.clients)


def test_arming_alone_never_relabels_a_nonpositive_state_as_reconciled(tmp_path, dress, monkeypatch,
                                                                      capsys):  # noqa: F811
    """Risk 28 Dec: "reconciled" after arming only from a real successful ReconcileGate apply on
    exactly the armed generation, still positive now, by this armed writer. An unreconciled,
    moved, foreign-armed, session-unreconciled, upstream-lost or stream-frozen state publishes
    no "reconciled" from the after-arm step, and the heartbeat never turns it into one."""
    from stock_agent.ibkr import reconcile_gate as rg
    ops = _named_chain_to_stage2(tmp_path, dress, monkeypatch, capsys)

    async def start_b(c):
        gen = c.session.connection_generation
        gate = c._reconcile_gate

        def tail():
            return [e["event"] for e in rg.read_status(ops.data / DB)["events"]["events"]]

        def unreconciled():
            gate._ok_gen = None

        def moved():
            gate._ok_gen = gen + 1

        def foreign_arm():
            c._armed_gen = gen + 1

        def session_unreconciled():
            c.session.reconciled_generation = gen - 1

        def upstream_lost():
            c.session.upstream_lost = True

        def stream_frozen():
            c.stream.reason = lambda: "the market data stream is stale"   # instance shadow, removed below

        for name, spoil in (("unreconciled", unreconciled), ("moved", moved), ("foreign", foreign_arm),
                            ("session", session_unreconciled),
                            ("upstream", upstream_lost), ("stream", stream_frozen)):
            keep = (gate._ok_gen, c._armed_gen, c.session.upstream_lost, c.session.reconciled_generation)
            c._publish_gate("armed")                  # a fresh arming row on this writer
            before = tail()
            assert before[-1] == "armed", name
            spoil()
            c._publish_gate_after_arm()
            assert tail() == before, name             # no relabel by arming alone
            c._gate_beat_at = None                    # the (unchanged) heartbeat on the same state
            c._gate_heartbeat()
            assert "reconciled" not in tail()[len(before):], name
            assert rg.read_status(ops.data / DB)["status"]["event"] != "reconciled", name
            c.stream.__dict__.pop("reason", None)
            gate._ok_gen, c._armed_gen, c.session.upstream_lost, c.session.reconciled_generation = keep
        # restored: the genuine positive state publishes again
        c._publish_gate("armed")
        c._publish_gate_after_arm()
        assert tail()[-2:] == ["armed", "reconciled"]
    ops.start("write_enabled\n", then=start_b)
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in ops.clients)
