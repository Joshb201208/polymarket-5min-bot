"""The IBKR operator runner (stock_agent.ibkr_operator): exclusive use with the bot
stopped, the existing audited actions only, the durable store, no account id printed,
no order write on its connection, a read-only status, and risk's stage 2 evidence.

Synthetic data only: accounts U0000001 / U0000002, round prices, 0000-padded ids.
"""

from __future__ import annotations

import dataclasses
import fcntl
import io
import json
import logging
import subprocess
import sys
from types import SimpleNamespace

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.entry_fence import PROBE_LANE
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.settings import fingerprint
from tests.ibkr_mini_fake import NOW

from tests.test_ibkr_probe_store import _order as _probe_order
from tests.test_ibkr_entry_fence import DAY3, SPYX_CON, _exit, _production_defaults
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, make, own_lot, run  # noqa: F401

FP = f"fp:{fingerprint(LIVE)}"
OTHER = "U0000002"


@pytest.fixture(autouse=True)
def _production(monkeypatch):
    _production_defaults(monkeypatch)


class Alerts:
    """The AlertService surface the runner uses: alert() queues, flush() delivers."""

    def __init__(self, deliver=True, queued=()):
        self.outbox, self.sent, self.deliver, self.kw = list(queued), [], deliver, []

    def alert(self, severity, title, body, key=None, **kw):
        self.outbox.append((severity, title, body, key))
        self.kw.append(kw)
        return True

    async def flush(self, **_kw):
        if not self.deliver:
            raise OSError("no network")
        self.sent += self.outbox
        n, self.outbox = len(self.outbox), []
        return n


def synthetic_epoch(db):
    """Lead/risk 4 Dec: approve-probe binds the ticket to an unexpired bootstrap epoch. A
    synthetic CLEAN record of a complete epoch with a dress-clear provenance (as after the
    paused A start), and the epoch identity row in the DB, for the offline verbs."""
    from datetime import datetime, timedelta, timezone

    from stock_agent.ibkr import write_interlock as wil

    now = datetime.now(timezone.utc)
    s = SqliteOrderStore(db)
    s.put_state(wil.EPOCH_KEY, "0" * 15 + "1", at=now)
    s.close()
    wil.write_state(db.with_name(db.name + ".write-interlock"), wil.CLEAN, epoch_id="0" * 15 + "1", init_complete=True, run_id="0" * 16,
                    binding={}, cleared_at=now.isoformat(), expires_at=(now + timedelta(seconds=wil.CLEAR_TTL_S)).isoformat(),
                    first_read_at=now.isoformat())


class Env:
    """A stopped-bot DATA_DIR with its orders DB, and a factory for the fake client."""

    def __init__(self, tmp_path, *, stage=1, lot=0):
        self.dir = tmp_path
        self.config = SimpleNamespace(DATA_DIR=tmp_path, BROKER="ibkr")
        SqliteOrderStore(tmp_path / op.ORDER_DB).close()       # the bot's durable store exists
        self.stage, self.lot = stage, lot
        self.clients: list = []
        self.alerts = Alerts()
        self.alert_factories = 0

    def settings(self, config):
        assert config is self.config
        return dataclasses.replace(make()[1].settings, expected_regime="margin_no_borrow", entry_stage=self.stage)

    def factory(self, config):
        assert config is self.config
        ib, c = make()
        c.orders = SqliteOrderStore(self.dir / op.ORDER_DB)
        c.settings = c.session.settings = self.settings(config)
        if self.lot:
            own_lot(c, ib, self.lot)
        else:
            ib.positions = []
        self.clients.append((ib, c))
        return c

    def _alerts(self, _cfg):
        self.alert_factories += 1
        return self.alerts

    def main(self, argv, factory=None, out=None):
        from stock_agent.ibkr import write_interlock as wil

        p = self.dir / (op.ORDER_DB + ".write-interlock")
        rec = wil.read_record(p)[0]
        if "approve-probe" in argv and rec is not None and rec["state"] == wil.CLEAN \
                and "epoch_id" not in rec:
            synthetic_epoch(self.dir / op.ORDER_DB)           # the A-start provenance the ticket binds to
        return op.main(list(argv), config=self.config, client_factory=factory or self.factory,
                       alert_factory=self._alerts, settings_factory=self.settings,
                       out=out if out is not None else io.StringIO())

    def __call__(self, *argv, factory=None):
        out = io.StringIO()
        code = self.main(argv, factory, out)
        text = out.getvalue()
        assert LIVE not in text and OTHER not in text            # no account id is ever printed
        return code, json.loads(text) if text.strip() else None

    def store(self):
        return SqliteOrderStore(self.dir / op.ORDER_DB)


NOT_AFTER = "2026-12-03T20:00:00+00:00"                      # DAY3: open 14:30, close 21:00 UTC


def _probe(*extra, session=DAY3, not_after=NOT_AFTER, exchange="ARCA"):
    return ("approve-probe", "--symbol", "SPYX", "--con-id", str(SPYX_CON), "--primary-exchange", exchange,
            "--limit", "30", "--session", session.isoformat(), "--not-after", not_after, *extra)


# ================================================================ exclusivity / preconditions

def test_refuses_while_the_bot_holds_the_state_directory_lock(tmp_path):
    env = Env(tmp_path)
    with (tmp_path / op.LOCK_FILE).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for argv in (("status",), ("revoke-probe",)):
            code, body = env("--by", "operator", *argv)
            assert code == 3 and "stop the bot first" in body["error"]
    assert env.clients == [] and env.alert_factories == 0


def test_holds_the_lock_for_the_whole_action(tmp_path):
    env = Env(tmp_path)
    seen = []

    def factory(config):
        with (tmp_path / op.LOCK_FILE).open("a") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        seen.append(1)
        return env.factory(config)
    assert env("--by", "operator", "revoke-probe", factory=factory)[0] == 0 and seen == [1]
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


def test_a_settings_error_is_a_redacted_json_precondition(tmp_path, monkeypatch):
    """Security 3: a malformed .env (SettingsError is a ValueError) is exit 3 JSON, scrubbed."""
    from stock_agent.config import SettingsError

    def bad():
        raise SettingsError(f"IBKR_ACCOUNT={OTHER} is not valid; token=abc123secret")
    monkeypatch.setattr(op, "_load_config", bad)
    out = io.StringIO()
    assert op.main(["--by", "operator", "status"], out=out) == 3
    body = json.loads(out.getvalue())
    assert "SettingsError" in body["error"] and OTHER not in out.getvalue() and "abc123secret" not in out.getvalue()


@pytest.mark.parametrize("argv", [["status"], ["--by", "  ", "status"], ["--by", "op"], ["--by", "op", "nope"],
                                  ["--by", "op", "set-stage", "3"]])
def test_usage_errors_need_an_operator_name_and_a_known_action(tmp_path, argv):
    env = Env(tmp_path)
    assert env.main(argv) == 2 and env.clients == []


def test_refuses_without_a_pinned_account(tmp_path):
    env = Env(tmp_path)

    def factory(config):
        c = env.factory(config)
        c.settings = dataclasses.replace(c.settings, account="")
        return c
    code, body = env("--by", "operator", "revoke-probe", factory=factory)
    assert code == 3 and "no pinned IBKR account" in body["error"] and env.alert_factories == 0


# ================================================================ status: read only (risk R2)

def test_status_is_read_only_and_shows_stage_ticket_and_blockers_by_fingerprint(tmp_path):
    env = Env(tmp_path)
    assert env(*_probe(), "--by", "operator")[0] == 2           # --by goes before the action
    assert env("--by", "operator", *_probe())[0] == 0
    before = env.alert_factories, len(env.clients)
    files = sorted(p.name for p in tmp_path.iterdir())
    code, body = env("--by", "operator", "status")
    assert code == 0 and body["account"] == FP
    assert (env.alert_factories, len(env.clients)) == before    # no client, no alert service
    assert sorted(p.name for p in tmp_path.iterdir()) == files  # no fill journal or other file created
    r = body["result"]
    assert r["effective_stage"] == 1 and r["stage_cap"] == 2 and r["rollback"] is None
    assert r["durable"]["ticket"]["account"] == FP and r["durable"]["ticket"]["con_id"] == str(SPYX_CON)
    assert r["open_entry_intents"] == [] and r["open_sell_intents"] == {}


def test_status_leaves_a_queued_alert_queued(tmp_path):
    """Risk R2: an alert the bot queued before it stopped stays queued after status."""
    env = Env(tmp_path)
    env.alerts = Alerts(queued=[("critical", "bot alert", "queued by the bot", "k")])
    assert env("--by", "operator", "status")[0] == 0
    assert env.alerts.outbox == [("critical", "bot alert", "queued by the bot", "k")] and env.alerts.sent == []
    assert env.alert_factories == 0


def test_status_reads_back_the_consumed_probe_record_by_fingerprint(tmp_path):
    """After the bot's consume_probe: no live ticket, probe_used, and the consumed record."""
    from datetime import datetime, timezone

    env = Env(tmp_path)
    assert env("--by", "operator", *_probe())[0] == 0
    code, body = env("--by", "operator", "declare-resubmit-off")      # the audited preflight
    assert code == 0 and body["result"]["resubmit_off"] == body["result"]["ticket_rev"]
    store = env.store()
    st = store.fence_state()
    at = datetime(2026, 12, 3, 14, 40, tzinfo=timezone.utc)
    order = _probe_order(ref="sa-probe-00000000000a", at=at, ny_day=DAY3)
    store.consume_probe(order, lane=PROBE_LANE, client_id=7, submitted_at=at, qty=1.0, at=at,
                        ticket_rev=st["ticket_rev"])                        # the store's one atomic consume
    store.close()
    code, body = env("--by", "operator", "status")
    d = body["result"]["durable"]
    assert code == 0 and d["ticket"] is None and d["probe_used"] is True
    assert d["probe"]["ref"] == "sa-probe-00000000000a" and d["probe"]["account"] == FP
    assert d["probe"]["primary_exchange"] == "ARCA" and d["probe"]["at"].startswith("2026-12-03T14:40:00")
    assert body["result"]["rollback"] is None, body["result"]["rollback"]
    assert body["result"]["probe_record"] == d["probe"]
    code, again = env("--by", "operator", *_probe())               # a spent probe is never re-armed
    assert code == 1 and "ValueError" in again["error"] and env.store().fence_state()["ticket"] is None
    (tmp_path / (op.ORDER_DB + ".hw")).write_text("{bad")          # rolled back: no probe is proven
    body = env("--by", "operator", "status")[1]["result"]
    assert body["probe_record"] is None and body["durable"]["probe"]["ref"] == "sa-probe-00000000000a"


def test_a_stored_record_of_another_account_reads_as_a_mismatch_without_the_raw_id(tmp_path):
    """Risk: a nested account field is fingerprinted from its own value, not the pin."""
    env = Env(tmp_path)
    assert env("--by", "operator", *_probe())[0] == 0
    store = env.store()
    st = store.fence_state()
    store._db.execute("UPDATE entry_fence SET state=? WHERE id=1",       # test fixture: an old/restored ticket
                      (entry_fence.dump(dict(st, ticket=dict(st["ticket"], account=OTHER))),))
    store._db.commit()
    store.close()
    code, body = env("--by", "operator", "status")
    assert code == 0 and body["account"] == FP
    assert body["result"]["durable"]["ticket"]["account"] == f"fp:{fingerprint(OTHER)} (account mismatch)"


def test_status_never_writes_the_orders_db(tmp_path):
    env = Env(tmp_path)
    ro = op._read_only_store(tmp_path / op.ORDER_DB)
    with pytest.raises(Exception, match="readonly"):
        ro._db.execute("INSERT INTO adapter_state (key, value, at) VALUES ('x', '1', 'now')")
    ro.close()
    assert env("--by", "operator", "status")[0] == 0


def test_status_reports_a_rolled_back_db_as_stage_1_without_a_ticket(tmp_path):
    env = Env(tmp_path)
    env("--by", "operator", *_probe())
    (tmp_path / (op.ORDER_DB + ".hw")).write_text("{bad")
    code, body = env("--by", "operator", "status")
    assert code == 0 and "unreadable" in body["result"]["rollback"]
    assert body["result"]["durable"]["ticket"] is None and body["result"]["effective_stage"] == 1


# ================================================================ offline actions

def test_approve_probe_stores_the_p1_ticket_through_the_audited_action(tmp_path):
    env = Env(tmp_path)
    code, body = env("--by", "operator", *_probe(exchange="arca"))
    assert code == 0 and not env.clients[-1][0].isConnected()
    t = env.store().fence_state()["ticket"]
    assert t == dict(account=LIVE, symbol="SPYX", con_id=str(SPYX_CON), primary_exchange="ARCA", side="BUY", qty="1",
                     order_type="LMT", limit="30", max_cost="37.50", tif="DAY", outside_rth="false",
                     session=DAY3.isoformat(), not_after=NOT_AFTER)
    assert "ref" not in t and body["result"]["ticket"]["account"] == FP
    rev = env("--by", "operator", "status")[1]["result"]["ticket_rev"]
    assert isinstance(rev, int) and rev >= 1
    env("--by", "operator", "revoke-probe")
    assert env("--by", "operator", "status")[1]["result"]["ticket_rev"] == rev + 1
    log = env.store()._db.execute("SELECT client_order_id FROM entry_fence_log").fetchall()
    assert ("operator operator",) in log


@pytest.mark.parametrize("argv", [
    ("--ref", "sa-probe-1"),                                    # P1: the operator never names the order ref
    ("--expires", "2026-12-03T20:00:00+00:00"),
])
def test_the_retired_ticket_options_are_usage_errors(tmp_path, argv):
    env = Env(tmp_path)
    assert env.main(["--by", "operator", *_probe(*argv)]) == 2 and env.clients == []


def test_an_unlisted_primary_exchange_is_a_usage_error(tmp_path):
    env = Env(tmp_path)
    assert env.main(["--by", "operator", *_probe(exchange="OTC")]) == 2 and env.clients == []


@pytest.mark.parametrize("extra,not_after,why", [
    (("--max-cost", "37.51"), NOT_AFTER, "all-in ceiling"),
    (("--max-cost", "0"), NOT_AFTER, "all-in ceiling"),
    ((), "2026-12-03T20:56:00+00:00", "close - 5 min"),          # after close - 5 min
    ((), "2026-12-03T14:35:00+00:00", "open + 5 min"),           # not after open + 5 min
    ((), "2026-12-03T15:00:00-05:00", "UTC"),                    # needs an explicit UTC offset
    ((), "2026-12-03T20:00:00", "UTC"),
])
def test_a_bad_probe_ticket_is_refused_and_nothing_is_stored(tmp_path, extra, not_after, why):
    env = Env(tmp_path)
    code, body = env("--by", "operator", *_probe(*extra, not_after=not_after))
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


# ================================================================ stage 2 (risk R1)

def test_set_stage_2_without_a_stored_envelope_is_refused_and_changes_nothing(tmp_path):
    """Stage 2 fast path (Risk 133b1567): no move to stage 2 without the durable envelope."""
    env = Env(tmp_path, stage=2)
    code, body = env("--by", "operator", "set-stage", "2")
    assert code == 1 and "envelope" in body["error"] and env.store().fence_state()["stage"] == 1
    ib, _c = env.clients[-1]
    assert ib.placed == [] and ib.cancelled == [] and env.alerts.sent == []


def test_set_envelope_stores_step_1_with_digests_and_readback_and_refuses_looser(tmp_path):
    from stock_agent.ibkr import stage2_envelope as s2e
    from tests.ibkr_mode_pin_shim import bound_test_envelope

    env = Env(tmp_path)
    code, body = env("--by", "operator", "set-envelope", "--step", "1", "--regime", "margin_no_borrow", "--max-order-usd", "1300")
    assert code == 1 and "looser" in body["error"] and env.store().fence_state()["envelope"] is None
    code, body = env("--by", "operator", "set-envelope", "--step", "1", "--regime", "margin_no_borrow")
    r = body["result"]
    assert code == 0 and r["before_sha256"] == "none" and r["envelope"] == s2e.to_dict(bound_test_envelope())
    assert r["after_sha256"] == s2e.digest(env.store().fence_state()["envelope"])
    assert "Stage 2 envelope set to step 1: 1250 USD per order, 5000 USD per day" in body["alert"]
    code, body = env("--by", "operator", "set-envelope", "--step", "1", "--regime", "margin_no_borrow", "--max-order-usd", "1000")
    assert code == 0 and body["result"]["before_sha256"] == r["after_sha256"]
    assert env.store().fence_state()["envelope"]["max_order_usd"] == "1000"
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in env.clients)


@pytest.mark.parametrize("regime,cfg,why", [
    ("regt", "margin_no_borrow", "not the pinned IBKR_EXPECTED_REGIME"),       # no adoption, no mismatch
    ("regt", "regt", "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"),  # live is margin_no_borrow only
    ("cash", "cash", "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"),  # live cash: dropped 29 Dec
    ("margin_no_borrow", "", "not the pinned IBKR_EXPECTED_REGIME"),
])
def test_set_envelope_binds_only_the_pinned_regime_and_live_is_margin_no_borrow_only(tmp_path, regime, cfg, why):
    """Risk addendum 78a2c069 item 1 / Security 218be1e2 s.1: the regime is an explicit operator
    value equal to the pin; live never stores regt; nothing is stored on a refusal."""
    env = Env(tmp_path)
    base = env.settings

    def settings(config):
        return dataclasses.replace(base(config), expected_regime=cfg)
    env.settings = settings
    code, body = env("--by", "operator", "set-envelope", "--step", "1", "--regime", regime)
    assert code == 1 and why in body["error"] and env.store().fence_state()["envelope"] is None
    assert all(ib.placed == [] and ib.cancelled == [] for ib, _c in env.clients)


def test_set_envelope_refuses_without_an_envelope_key(tmp_path, monkeypatch):
    from stock_agent.ibkr import mode_pin

    def no_key(settings, data_dir):
        raise ValueError("the envelope key is missing or unreadable")
    monkeypatch.setattr(mode_pin, "KEY_PROVIDER", no_key)
    env = Env(tmp_path)
    code, body = env("--by", "operator", "set-envelope", "--step", "1", "--regime", "margin_no_borrow")
    assert code == 1 and "envelope key is missing" in body["error"] and env.store().fence_state()["envelope"] is None


def test_set_stage_2_needs_a_clean_interlock_then_is_the_audited_adapter_action(tmp_path):
    from stock_agent.ibkr import write_interlock as wil

    env = Env(tmp_path, stage=2)
    assert env("--by", "operator", "set-envelope", "--step", "1", "--regime", "margin_no_borrow")[0] == 0
    p = tmp_path / (op.ORDER_DB + ".write-interlock")
    wil.write_state(p, wil.HELD, by="test-fixture", why="synthetic hold")
    code, body = env("--by", "operator", "set-stage", "2")
    assert code == 1 and "write interlock" in body["error"] and env.store().fence_state()["stage"] == 1
    wil.write_state(p, wil.CLEAN, by="test-fixture")
    code, body = env("--by", "operator", "set-stage", "2")
    assert code == 0 and env.store().fence_state()["stage"] == 2, body
    assert body["alert"] == "IBKR operator (operator): durable entry stage set to 2 (an unused probe ticket is revoked)"


def test_a_refused_action_never_flushes_the_outbox(tmp_path):
    env = Env(tmp_path)
    env.alerts = Alerts(queued=[("critical", "bot alert", "queued by the bot", "k")])
    code, body = env("--by", "operator", "resolve-sell", "sa-0000009")
    assert code == 1 and env.alerts.sent == [] and body["alerts_pending"] == 1
    code, body = env("--by", "operator", *_probe("--max-cost", "40"))
    assert code == 1 and env.alerts.sent == [] and body["alerts_pending"] == 1


@pytest.mark.parametrize("where", ["settings", "client", "alerts"])
def test_factory_failures_are_redacted_precondition_errors(tmp_path, where):
    """Risk: settings/client/alert construction errors stay inside the redaction (exit 3)."""
    env = Env(tmp_path)

    def boom(_cfg):
        raise RuntimeError(f"init failed for {LIVE} and {OTHER}")
    if where == "settings":
        env.settings = boom
        argv = ("status",)
    elif where == "client":
        env.factory = boom
        argv = ("revoke-probe",)
    else:
        env._alerts = boom
        argv = ("revoke-probe",)
    code, body = env("--by", "operator", *argv)
    assert code == 3 and "RuntimeError: init failed" in body["error"]


def test_set_stage_1_is_an_audited_action(tmp_path, monkeypatch):
    env = Env(tmp_path, stage=2)
    with monkeypatch.context() as m:                    # a DB an older release left at stage 2
        m.setattr(entry_fence, "STAGE_CAP", 2)
        from stock_agent.ibkr import stage2_envelope as s2e
        from tests.ibkr_mode_pin_shim import bound_test_envelope
        env.store().fence_operator(by="operator", at=NOW, set_stage=2, envelope=s2e.to_dict(bound_test_envelope()))
    code, body = env("--by", "operator", "set-stage", "1")
    assert code == 0 and env.store().fence_state()["stage"] == 1
    assert body["alert"] == "IBKR operator (operator): durable entry stage set to 1 (an unused probe ticket is revoked)"


# ================================================================ other connecting actions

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
    code, body = env("--by", "operator", "resolve-sell", "sa-0000005", factory=_inactive_sell(env))
    ib, _c = env.clients[-1]
    assert code == 1 and body["result"] == {"client_order_id": "sa-0000005", "proven": False}
    assert ib.cancelled == [] and len(ib.placed) == 1
    assert "sa-0000005" in env.store().open_sell_intents()
    assert "alert" not in body                                   # nothing changed: no operator alert
    assert env.alerts.sent == []                                  # refused: never flushed
    assert any("resolve_sell refused" in a[1] for a in env.alerts.outbox)  # the adapter's alert, queued for the bot


def test_resolve_sell_releases_on_broker_proof_with_one_alert(tmp_path):
    env = Env(tmp_path, stage=2, lot=2)
    code, body = env("--by", "operator", "resolve-sell", "sa-0000005", factory=_inactive_sell(env, cancelled_at_ibkr=True))
    ib, _c = env.clients[-1]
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
    assert env.alerts.kw[-1] == {"mirror_telegram": True}         # alerts: a Telegram audit copy
    assert body["alert"] == ("IBKR operator (operator): stage 1 probe ticket stored: BUY 1 SPYX (conId 1340, ARCA) "
                             "LMT <= 30, all-in <= 37.50 USD, DAY, RTH only, session 2026-12-03, not after "
                             "2026-12-03T20:00:00+00:00; the running bot sends it")
    assert LIVE not in repr(env.alerts.sent)
    env("--by", "operator", "revoke-probe")
    env("--by", "operator", "reset-cumulative")
    assert [a[2].split(": ", 1)[1] for a in env.alerts.sent[1:]] == [
        "stage 1 probe ticket revoked", "cumulative entry budget reset (cumulative now 0 USD)"]
    assert len({a[3] for a in env.alerts.sent}) == 3             # distinct keys: never deduplicated


def test_refusals_send_no_operator_action_alert(tmp_path):
    env = Env(tmp_path)
    env("--by", "operator", *_probe("--max-cost", "40"))
    assert env.alerts.sent == []


def test_an_undelivered_alert_stays_queued_and_is_reported(tmp_path):
    env = Env(tmp_path)
    env.alerts = Alerts(deliver=False)
    code, body = env("--by", "operator", "revoke-probe")
    assert code == 0 and body["alerts_pending"] == 1 and env.alerts.outbox[0][2] == body["alert"]


def test_any_ibkr_account_id_in_an_error_or_alert_is_scrubbed(tmp_path):
    """Security 2: a mismatched or linked account (not the pinned one) is redacted too."""
    env = Env(tmp_path)

    def factory(config):
        c = env.factory(config)

        async def boom(**_k):
            c.session.alert("critical", f"linked {OTHER}", f"gateway reported DU0000001 and {LIVE}", "k")
            raise ValueError(f"account {OTHER} / FA0000001 does not match {LIVE}")
        c.entry_stage_action = boom
        return c
    # B11 risk T1: only a connecting verb installs the session alert hook (an offline verb
    # never does), so the session page is raised under one
    code, body = env("--by", "operator", "clear-rollback", factory=factory)
    assert code == 1 and FP in body["error"] and "FA0000001" not in body["error"]
    sent = repr(env.alerts.outbox)                               # refused: queued, not flushed
    assert OTHER not in sent and "DU0000001" not in sent and LIVE not in sent and FP in sent


# ================================================================ logging (security 1)

def test_log_records_during_the_action_are_scrubbed(tmp_path, caplog):
    env = Env(tmp_path)
    real = op._act

    async def act(client, args, by, account, say):
        logging.getLogger("stock_agent.ibkr.client").warning("pinned %s other %s", account, OTHER)
        return await real(client, args, by, account, say)
    with caplog.at_level(logging.WARNING):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(op, "_act", act)
            assert env("--by", "operator", "revoke-probe")[0] == 0
    assert LIVE not in caplog.text and OTHER not in caplog.text
    # order-independent: another test may leave logging_setup's own filter installed, which
    # redacts the id to [REDACTED] before the runner fingerprints it; either way no raw id
    assert f"pinned {FP}" in caplog.text or "pinned [REDACTED]" in caplog.text


_LAST_RESORT = r"""
import io, json, logging, sys
from types import SimpleNamespace
from stock_agent import ibkr_operator as op
assert logging.getLogger().handlers == []
red = op.Redactor("U0000001", "fp:x", None)
with op._Scrubbing(red):
    logging.getLogger("ib_async.wrapper").warning("account U0000001 linked U0000002")
    try:
        raise ValueError("boom U0000001")
    except ValueError:
        logging.getLogger("stock_agent.ibkr.client").exception("failed for U0000001")
"""


def test_the_last_resort_handler_is_scrubbed_with_no_root_handlers():
    got = subprocess.run([sys.executable, "-B", "-c", _LAST_RESORT], capture_output=True, text=True, timeout=60)
    assert got.returncode == 0, got.stderr
    assert "U0000001" not in got.stderr and "U0000002" not in got.stderr
    assert "account fp:x linked" in got.stderr and "ValueError: boom fp:x" in got.stderr


def test_the_module_runs_and_shows_its_usage():
    got = subprocess.run([sys.executable, "-B", "-m", "stock_agent.ibkr_operator", "--help"],
                         capture_output=True, text=True, timeout=60)
    assert got.returncode == 0 and "--by" in got.stdout and "approve-probe" in got.stdout


# ================================================================ risk (b)/(c): the offline clears

def test_no_offline_verb_lowers_a_write_interlock_or_an_entry_freeze(tmp_path):
    """Security S1A / lead: no free-text clear in this release. clear-entry-freeze refuses,
    there is no clear-write-interlock verb, and both leave the records byte-identical."""
    from stock_agent.ibkr import write_interlock as wil

    env = Env(tmp_path)
    store = env.store()
    lock, frz = wil.interlock_path(store), wil.freeze_path(store)
    wil.write_state(lock, wil.FAULT, why="sell evidence write failed (test)")
    wil.write_freezes(frz, {"probe_stop": "probe filled without a verified stop (test)"})
    store.close()
    before = lock.read_bytes(), frz.read_bytes()
    st = env("--by", "operator", "status")[1]["result"]["write_interlock"]
    assert st["state"] == wil.FAULT and "sell-evidence" in st["held"] and st["entry_freezes"] == ["probe_stop"]
    code, body = env("--by", "operator", "clear-entry-freeze", "--proof", "stop placed by hand at IBKR (test)")
    assert code == 1 and "not available in this release" in body["error"]
    code, _body = env("--by", "operator", "clear-write-interlock", "--proof", "reconciled with IBKR (test)")
    assert code == 2                                                            # argparse: no such verb
    assert (lock.read_bytes(), frz.read_bytes()) == before
    assert all(not c.session.started for _ib, c in env.clients)                # offline: never connected


def test_init_orders_db_bootstraps_a_new_empty_data_dir_only(tmp_path):
    """Bootstrap on a new empty epoch: no connect, an empty stage 1 DB and a write
    interlock held as bootstrap_unproven; approve-probe is refused until the bootstrap clear and
    a first start re-prove the account empty (tests/test_ibkr_bootstrap_interlock.py)."""
    from stock_agent.ibkr import write_interlock as wil

    data = tmp_path / "fresh"
    data.mkdir()
    env = Env(tmp_path)
    env.dir, env.config = data, SimpleNamespace(DATA_DIR=data, BROKER="ibkr")
    code, body = env("--by", "operator", "status")
    assert code == 3 and "no ibkr_orders.sqlite3" in body["error"]               # as before: refused
    code, body = env("--by", "operator", "init-orders-db")
    assert code == 0 and body["result"] == {"stage": 1, "ticket": None, "write_interlock": wil.BOOTSTRAP}
    assert env.clients == [] and "orders DB created" in env.alerts.sent[-1][2]    # offline, audited
    code, body = env("--by", "operator", *_probe())
    assert code != 0 and "interlock" in body["error"]                   # approve-probe refused while held
    st = env("--by", "operator", "status")[1]["result"]["write_interlock"]
    assert st["state"] == wil.BOOTSTRAP and "no broker proof" in st["held"]       # an empty dir is not evidence
    for name in op.INIT_REFUSES:                                                  # never over any history
        d = tmp_path / ("x" + name.replace(".", "_"))
        d.mkdir()
        (d / name).write_text("")
        env.dir, env.config = d, SimpleNamespace(DATA_DIR=d, BROKER="ibkr")
        code, body = env("--by", "operator", "init-orders-db")
        assert code == 3 and "new empty data dir only" in body["error"] and name in body["error"]
        assert sorted(p.name for p in d.iterdir()) == [name] and (d / name).read_text() == ""   # untouched
