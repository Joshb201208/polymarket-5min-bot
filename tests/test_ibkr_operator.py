"""The IBKR operator runner (stock_agent.ibkr_operator): exclusive use with the bot
stopped, the existing audited actions only, the durable store, no account id printed,
and no order write on its connection.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import dataclasses
import fcntl
import io
import json
import logging
from types import SimpleNamespace

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.settings import fingerprint
from tests.test_ibkr_entry_fence import DAY3, SPYX_CON, _exit, _production_defaults
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, make, own_lot, run  # noqa: F401

FP = f"fp:{fingerprint(LIVE)}"


@pytest.fixture(autouse=True)
def _production(monkeypatch):
    _production_defaults(monkeypatch)


class Alerts:
    """The AlertService surface the runner uses: alert() queues, flush() delivers."""

    def __init__(self, deliver=True):
        self.outbox, self.sent, self.deliver = [], [], deliver

    def alert(self, severity, title, body, key=None, **_kw):
        self.outbox.append((severity, title, body, key))
        return True

    async def flush(self, **_kw):
        if not self.deliver:
            raise OSError("no network")
        self.sent += self.outbox
        n, self.outbox = len(self.outbox), []
        return n


class Env:
    """A stopped-bot DATA_DIR with its orders DB, and a factory for the fake client."""

    def __init__(self, tmp_path, *, stage=1, lot=0):
        self.dir = tmp_path
        self.config = SimpleNamespace(DATA_DIR=tmp_path, BROKER="ibkr")
        SqliteOrderStore(tmp_path / op.ORDER_DB)       # the bot's durable store exists
        self.stage, self.lot = stage, lot
        self.clients: list = []
        self.alerts = Alerts()

    def factory(self, config):
        assert config is self.config
        ib, c = make()
        c.orders = SqliteOrderStore(self.dir / op.ORDER_DB)
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="cash",
                                                              entry_stage=self.stage)
        if self.lot:
            own_lot(c, ib, self.lot)
        else:
            ib.positions = []
        self.clients.append((ib, c))
        return c

    def main(self, argv, factory=None, out=None):
        return op.main(list(argv), config=self.config, client_factory=factory or self.factory,
                       alert_factory=lambda cfg: self.alerts, out=out if out is not None else io.StringIO())

    def __call__(self, *argv):
        out = io.StringIO()
        code = op.main(list(argv), config=self.config, client_factory=self.factory,
                       alert_factory=lambda cfg: self.alerts, out=out)
        text = out.getvalue()
        assert LIVE not in text                       # the account id is never printed
        return code, json.loads(text) if text.strip() else None

    def store(self):
        return SqliteOrderStore(self.dir / op.ORDER_DB)


def _probe(*extra):
    return ("approve-probe", "--symbol", "SPYX", "--con-id", str(SPYX_CON), "--limit", "30",
            "--ref", "sa-probe-1", "--session", DAY3.isoformat(), *extra)


# ================================================================ exclusivity / preconditions

def test_refuses_while_the_bot_holds_the_state_directory_lock(tmp_path):
    env = Env(tmp_path)
    with (tmp_path / op.LOCK_FILE).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, body = env("--by", "operator", "status")
    assert code == 3 and "stop the bot first" in body["error"] and env.clients == []


def test_holds_the_lock_for_the_whole_action(tmp_path):
    env = Env(tmp_path)
    seen = []

    def factory(config):
        with (tmp_path / op.LOCK_FILE).open("a") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        seen.append(1)
        return env.factory(config)
    assert env.main(["--by", "operator", "status"], factory, io.StringIO()) == 0 and seen == [1]
    with (tmp_path / op.LOCK_FILE).open("a") as after:          # released afterwards
        fcntl.flock(after, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_refuses_an_empty_data_directory_and_another_broker(tmp_path):
    env = Env(tmp_path)
    (tmp_path / op.ORDER_DB).unlink()
    code, body = env("--by", "operator", "status")
    assert code == 3 and "fresh install" in body["error"] and not (tmp_path / op.ORDER_DB).exists()
    (tmp_path / "x").mkdir()
    env2 = Env(tmp_path / "x")
    env2.config.BROKER = "alpaca"
    code, body = env2("--by", "operator", "status")
    assert code == 3 and "not ibkr" in body["error"] and env2.clients == []


@pytest.mark.parametrize("argv", [["status"], ["--by", "  ", "status"], ["--by", "op"], ["--by", "op", "nope"],
                                  ["--by", "op", "set-stage", "3"]])
def test_usage_errors_need_an_operator_name_and_a_known_action(tmp_path, argv, capsys):
    env = Env(tmp_path)
    assert env.main(argv, env.factory, io.StringIO()) == 2
    assert env.clients == []


def test_refuses_without_a_pinned_account(tmp_path):
    env = Env(tmp_path)

    def factory(config):
        c = env.factory(config)
        c.settings = dataclasses.replace(c.settings, account="")
        return c
    out = io.StringIO()
    assert env.main(["--by", "operator", "status"], factory, out) == 3
    assert "no pinned IBKR account" in out.getvalue()


# ================================================================ offline actions

def test_status_is_offline_and_shows_stage_ticket_and_blockers_by_fingerprint(tmp_path):
    env = Env(tmp_path)
    assert env(*_probe(), "--by", "operator")[0] == 2           # --by goes before the action
    assert env("--by", "operator", *_probe())[0] == 0
    code, body = env("--by", "operator", "status")
    ib, c = env.clients[-1]
    assert code == 0 and body["account"] == FP and not ib.isConnected() and not c.session.started
    r = body["result"]
    assert r["effective_stage"] == 1 and r["stage_cap"] == 2 and r["rollback"] is None
    assert r["durable"]["ticket"]["account"] == FP and r["durable"]["ticket"]["con_id"] == str(SPYX_CON)
    assert r["open_entry_intents"] == [] and r["open_sell_intents"] == {}


def test_approve_probe_stores_the_pinned_ticket_through_the_audited_action(tmp_path):
    env = Env(tmp_path)
    code, body = env("--by", "operator", *_probe())
    assert code == 0 and not env.clients[-1][0].isConnected()
    t = env.store().fence_state()["ticket"]
    close = entry_fence.session_hours(DAY3)[1]
    assert t == dict(account=LIVE, symbol="SPYX", con_id=str(SPYX_CON), side="BUY", qty="1", order_type="LMT",
                     limit="30", max_cost="37.50", ref="sa-probe-1", tif="DAY", outside_rth="false",
                     session=DAY3.isoformat(), expires=close.isoformat())
    log = env.store()._db.execute("SELECT client_order_id FROM entry_fence_log").fetchall()
    assert ("operator operator",) in log


@pytest.mark.parametrize("extra,why", [(("--max-cost", "37.51"), "all-in ceiling"),
                                       (("--max-cost", "0"), "all-in ceiling"),
                                       (("--expires", "2026-12-03T11:00:00-05:00"), "expires before")])
def test_a_bad_probe_ticket_is_refused_and_nothing_is_stored(tmp_path, extra, why):
    env = Env(tmp_path)
    code, body = env("--by", "operator", *_probe(*extra))
    assert code == 1 and why in body["error"] and env.store().fence_state()["ticket"] is None


def test_a_non_trading_session_is_refused(tmp_path):
    env = Env(tmp_path)
    argv = list(_probe())
    argv[argv.index("--session") + 1] = "2026-12-05"           # a Saturday
    code, body = env("--by", "operator", *argv)
    assert code == 1 and "not a NY trading day" in body["error"]


def test_revoke_probe_and_reset_cumulative(tmp_path):
    env = Env(tmp_path)
    env("--by", "operator", *_probe())
    assert env("--by", "operator", "revoke-probe")[0] == 0
    assert env.store().fence_state()["ticket"] is None
    code, body = env("--by", "operator", "reset-cumulative")
    assert code == 0 and body["result"]["cum_usd"] == "0"


# ================================================================ connecting actions

def test_set_stage_2_needs_a_risk_gate_reference_and_logs_it(tmp_path):
    env = Env(tmp_path, stage=2)
    code, body = env("--by", "operator", "set-stage", "2")
    assert code == 1 and "--risk-gate" in body["error"] and env.store().fence_state()["stage"] == 1
    code, body = env("--by", "operator", "set-stage", "2", "--risk-gate", "RISK-0001")
    ib, c = env.clients[-1]
    assert code == 0 and body["result"]["stage"] == 2 and env.store().fence_state()["stage"] == 2
    assert not ib.isConnected() and ib.placed == [] and ib.cancelled == []
    log = env.store()._db.execute("SELECT client_order_id FROM entry_fence_log").fetchall()
    assert ("operator operator (risk gate RISK-0001)",) in log
    assert body["alert"] == ("IBKR operator (operator): durable entry stage set to 2 under "
                             "risk gate RISK-0001 (an unused probe ticket is revoked)")
    assert env("--by", "operator", "set-stage", "1")[0] == 0 and env.store().fence_state()["stage"] == 1


def test_set_stage_is_refused_by_the_adapter_with_a_working_stock_buy(tmp_path):
    env = Env(tmp_path, stage=2)

    def factory(config):
        c = env.factory(config)
        ib = env.clients[-1][0]
        real = ib.trades

        def trades():
            t = SimpleNamespace(contract=SimpleNamespace(secType="STK", conId=SPYX_CON),
                                order=SimpleNamespace(action="BUY", orderRef="sa-0000001", orderId=1, clientId=0,
                                                      permId=0, account=LIVE),
                                orderStatus=SimpleNamespace(status="Submitted", permId=0))
            return list(real()) + [t]
        ib.trades = trades
        return c
    out = io.StringIO()
    code = env.main(["--by", "operator", "set-stage", "2", "--risk-gate", "RISK-0001"], factory, out)
    assert code == 1 and "working stock BUY" in out.getvalue() and env.store().fence_state()["stage"] == 1
    assert LIVE not in out.getvalue()


def test_resolve_sell_without_a_reservation_is_refused(tmp_path):
    env = Env(tmp_path)
    code, body = env("--by", "operator", "resolve-sell", "sa-0000009")
    assert code == 1 and "no open sell reservation" in body["error"]


def test_clear_rollback_with_nothing_to_clear_is_refused_by_the_store(tmp_path):
    env = Env(tmp_path)
    code, body = env("--by", "operator", "clear-rollback")
    ib, _c = env.clients[-1]
    assert code == 1 and "nothing to clear" in body["error"] and ib.placed == [] and ib.cancelled == []


# ================================================================ the write guard

@pytest.mark.parametrize("name", op.WRITE_CALLS)
def test_the_guard_refuses_every_order_write_on_the_ib_and_its_socket_client(name):
    ib, _c = make()
    ib.client.placeOrder = ib.client.cancelOrder = lambda *a, **k: None
    op.guard(ib)
    with pytest.raises(op.WriteRefused):
        getattr(ib, name)(None, None)
    for low in ("placeOrder", "cancelOrder"):
        with pytest.raises(op.WriteRefused):
            getattr(ib.client, low)(1, None, None)
    assert ib.placed == [] and ib.cancelled == []


def _inactive_sell(env, *, cancelled_at_ibkr=False):
    """The bot's earlier life: an own SELL went Inactive (optionally then cancelled at IBKR)."""
    def factory(config):
        c = env.factory(config)
        ib = env.clients[-1][0]

        async def bot():
            assert await c.connect()
            await c.get_account()
            await c.entry_stage_action(by="operator", set_stage=2)
            await c.submit_order(_exit(qty=2, cid="sa-0000005"))
            ib.cancelOrder = lambda order, manualCancelOrderTime="": None    # the bot's own cancel: no answer
            ib.status(ib._trades[-1], "Inactive")
            if cancelled_at_ibkr:
                ib.status(ib._trades[-1], "Cancelled")
        run(bot())
        assert len(ib.placed) == 1
        ib.cancelled.clear()
        return c
    return factory


def test_a_cancel_of_an_inactive_own_sell_is_refused_and_the_sell_stays_blocked(tmp_path):
    """Risk: the adapter's sell proof (resync, resolve_sell) cancels an Inactive own SELL.
    Through the runner that cancel is refused and logged, nothing reaches the broker, and
    the reservation stays until IBKR proves the order terminal."""
    env = Env(tmp_path, stage=2, lot=2)
    out = io.StringIO()
    code = env.main(["--by", "operator", "resolve-sell", "sa-0000005"], _inactive_sell(env), out)
    ib, _c = env.clients[-1]
    body = json.loads(out.getvalue())
    assert code == 1 and body["result"] == {"client_order_id": "sa-0000005", "proven": False}
    assert ib.cancelled == [] and len(ib.placed) == 1 and LIVE not in out.getvalue()
    assert "sa-0000005" in env.store().open_sell_intents()
    assert "alert" not in body                                   # nothing changed: no operator alert
    assert any("resolve_sell refused" in a[1] for a in env.alerts.sent)   # the adapter's own alert, flushed


def test_resolve_sell_releases_on_broker_proof_with_one_alert(tmp_path):
    env = Env(tmp_path, stage=2, lot=2)
    out = io.StringIO()
    code = env.main(["--by", "operator", "resolve-sell", "sa-0000005"], _inactive_sell(env, cancelled_at_ibkr=True),
                    out)
    ib, _c = env.clients[-1]
    body = json.loads(out.getvalue())
    assert code == 0 and body["result"]["proven"] is True and ib.cancelled == []
    assert "sa-0000005" not in env.store().open_sell_intents()
    assert body["alert"] == "IBKR operator (operator): own SELL sa-0000005 released on broker proof"
    assert [a[2] for a in env.alerts.sent if a[1] == "IBKR operator action"] == [body["alert"]]


# ================================================================ alerts

def test_each_state_change_sends_one_scrubbed_alert_and_prints_the_same_line(tmp_path):
    env = Env(tmp_path)
    code, body = env("--by", "operator", *_probe())
    assert code == 0 and body["alerts_pending"] == 0
    assert env.alerts.sent == [("warning", "IBKR operator action", body["alert"], env.alerts.sent[0][3])]
    assert body["alert"].startswith("IBKR operator (operator): stage 1 probe ticket stored: BUY 1 SPYX (conId 1340) "
                                    "LMT 30, all-in <= 37.50 USD, DAY, RTH only")
    assert LIVE not in repr(env.alerts.sent)
    env("--by", "operator", "revoke-probe")
    env("--by", "operator", "reset-cumulative")
    assert [a[2].split(": ", 1)[1] for a in env.alerts.sent[1:]] == [
        "stage 1 probe ticket revoked", "cumulative entry budget reset (cumulative now 0 USD)"]
    assert len({a[3] for a in env.alerts.sent}) == 3             # distinct keys: never deduplicated


def test_status_and_refusals_send_no_operator_alert(tmp_path):
    env = Env(tmp_path)
    env("--by", "operator", "status")
    env("--by", "operator", *_probe("--max-cost", "40"))
    assert env.alerts.sent == []


def test_an_undelivered_alert_stays_queued_and_is_reported(tmp_path):
    env = Env(tmp_path)
    env.alerts = Alerts(deliver=False)
    code, body = env("--by", "operator", "revoke-probe")
    assert code == 0 and body["alerts_pending"] == 1 and env.alerts.outbox[0][2] == body["alert"]


def test_log_records_during_the_action_are_scrubbed_of_the_account_id(tmp_path, caplog):
    env = Env(tmp_path)
    real = op._act

    async def act(client, args, by, account):
        logging.getLogger("stock_agent.ibkr.client").warning("pinned %s", account)
        return await real(client, args, by, account)
    with caplog.at_level(logging.WARNING):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(op, "_act", act)
            assert env("--by", "operator", "status")[0] == 0
    assert LIVE not in caplog.text and f"pinned {FP}" in caplog.text


def test_the_module_runs_and_shows_its_usage():
    import subprocess
    import sys

    got = subprocess.run([sys.executable, "-B", "-m", "stock_agent.ibkr_operator", "--help"],
                         capture_output=True, text=True, timeout=60)
    assert got.returncode == 0 and "--by" in got.stdout and "approve-probe" in got.stdout
