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


class Ops:
    """The operator's shell: one DATA_DIR, the witness path, the live-shaped settings."""

    def __init__(self, tmp_path):
        self.data = tmp_path / "data"
        self.data.mkdir()
        wdir = tmp_path / "witness"
        wdir.mkdir(mode=0o700)
        wdir.chmod(0o700)
        self.config = SimpleNamespace(DATA_DIR=self.data, BROKER="ibkr",
                                      IBKR_STAGE2_WITNESS_FILE=str(wdir / "stage2.witness"))
        self.lock = self.data / (DB + ".write-interlock")
        self.clients: list = []
        self.sent: list = []

    def settings(self, _config=None):
        s = make()[1].settings
        assert s.allow_live is True and s.account == LIVE and s.port == mode_pin.LIVE_PORT   # live shape
        return dataclasses.replace(s, expected_regime="cash", entry_stage=2)

    def _client(self, config, *, tweak=None):
        ib, c = make()
        ib.now = datetime.now(timezone.utc)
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
    code, body = ops("set-envelope", "--step", "1", "--regime", "cash")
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
    clock = _to_clean(ops, dress)

    # offline verbs on CLEAN: the step 1 cash envelope, then the witness bound to it
    code, body = ops("set-envelope", "--step", "1", "--regime", "cash")
    assert code == 0, body
    assert body["result"]["before_sha256"] == "none"
    assert "Stage 2 envelope set to step 1: 1250 USD per order, 5000 USD per day" in body["alert"]
    assert "first entry 500 USD" in body["alert"]
    env = ops.factory(ops.config).orders.fence_state()["envelope"]
    assert env["account_mode"] == "live" and env["account_regime"] == "cash" and env["endpoint_port"] == 4001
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
    assert ops("set-envelope", "--step", "1", "--regime", "cash")[0] == 0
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
    assert ops("set-envelope", "--step", "1", "--regime", "cash")[0] == 0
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
