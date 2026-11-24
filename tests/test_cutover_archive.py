"""Cut-over archive/start/restore and once-per-session records (synthetic data only)."""
from __future__ import annotations

import fcntl
import json
from datetime import datetime, timezone

import pytest

from stock_agent import broker_epoch, cutover, session_records
from stock_agent.state_boot import build_ledger, prepare_ledger
from tests.ledger_helpers import Clock, StubBroker, make_ledger, run

T0 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("BROKER", "STATE_DB_PATH", "JOURNAL_DIR"):
        monkeypatch.delenv(k, raising=False)


def alpaca_dir(tmp_path):
    d = tmp_path / "alpaca"
    d.mkdir()
    sb = StubBroker()
    sb.pos("AAA", 10, 100)
    sb.fill("AAA", "buy", 10, 100)
    led = make_ledger(d, broker=sb)
    run(led.refresh("alpaca era"))
    led.store.close()
    (d / "alert_outbox.json").write_text("[]")
    (d / "market-calendar.json").write_text("{}")
    (d / ".env").write_text("NOT_A_REAL_KEY=x")
    (d / "runtime-health.json").write_text("{}")
    (d / "pause-trading").write_text("")
    (d / "logs").mkdir()
    (d / "logs" / "agent.log").write_text("x")
    return d


def test_archive_manifest_excludes_secrets_lock_runtime_and_freeze(tmp_path):
    d = alpaca_dir(tmp_path)
    arc = cutover.archive(d, tmp_path / "arc", now=T0)
    m = cutover.verify(arc)
    assert "state.db" in m["files"] and "alert_outbox.json" in m["files"]
    assert any(k.startswith("journal/") for k in m["files"])
    names = set(m["files"]) | set(m["not_archived"])
    assert not any(".env" in k for k in m["files"])
    assert {".env", "runtime-health.json", "pause-trading", "logs", "agent.lock"} <= names - set(m["files"])
    assert m["epoch"]["broker"] == "alpaca" and m["epoch"]["last_activity"]
    assert "NOT_A_REAL_KEY" not in (arc / "manifest.json").read_text()


def test_archive_refuses_while_agent_lock_is_held(tmp_path):
    d = alpaca_dir(tmp_path)
    with (d / "agent.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(cutover.CutoverError, match="agent.lock"):
            cutover.archive(d, tmp_path / "arc", now=T0)
    assert (d / "agent.lock").exists()


def test_verify_detects_tampering(tmp_path):
    arc = cutover.archive(alpaca_dir(tmp_path), tmp_path / "arc", now=T0)
    (arc / "alert_outbox.json").write_text("[1]")
    with pytest.raises(cutover.CutoverError, match="alert_outbox.json"):
        cutover.verify(arc)


def test_start_makes_a_fresh_stamped_ibkr_book_in_an_empty_dir(tmp_path, monkeypatch):
    arc = cutover.archive(alpaca_dir(tmp_path), tmp_path / "arc", now=T0)
    ib = tmp_path / "ibkr"
    with pytest.raises(cutover.CutoverError, match="empty"):
        (tmp_path / "busy").mkdir()
        (tmp_path / "busy" / "x.json").write_text("{}")
        cutover.start(tmp_path / "busy", arc, now=T0)
    out = cutover.start(ib, arc, now=T0)
    assert out["broker"] == "ibkr"
    monkeypatch.setenv("BROKER", "ibkr")
    b = prepare_ledger(build_ledger(ib, clock=Clock(T0)), ib)
    assert b.health.trading_block is None
    ep = broker_epoch.read(b.ledger.store)
    assert ep.broker == "ibkr" and ep.previous["broker"] == "alpaca"
    assert broker_epoch.history_line(b.ledger.store) == "History before 2026-12-01 was on alpaca."
    assert not b.ledger.store.query("SELECT 1 FROM broker_activities")        # nothing carried
    assert not b.ledger.store.query("SELECT 1 FROM positions_meta")


def test_restore_is_noop_on_untouched_dir_and_displaces_changed_files(tmp_path, monkeypatch):
    d = alpaca_dir(tmp_path)
    arc = cutover.archive(d, tmp_path / "arc", now=T0)
    assert cutover.restore(d, arc, now=T0)["restored"] == []
    (d / "alert_outbox.json").write_text('[{"x": 1}]')
    (d / "state.db").rename(d / "state.db.lost")
    res = cutover.restore(d, arc, now=T0)
    assert set(res["restored"]) == {"alert_outbox.json", "state.db"}
    assert (d / res["displaced_dir"] / "alert_outbox.json").exists()           # moved, never deleted
    assert (d / "pause-trading").exists() and (d / ".env").exists()             # never touched
    monkeypatch.setenv("BROKER", "alpaca")
    b = prepare_ledger(build_ledger(d, clock=Clock(T0)), d)
    assert b.health.trading_block is None and b.ledger.open_position_meta("AAA") is not None


def test_cli_refusal_exit_code(tmp_path, capsys):
    assert cutover.main(["verify", "--archive", str(tmp_path / "missing")]) == 2
    assert "refused" in capsys.readouterr().err


# ------------------------------------------------------------------ session records
def test_session_record_first_save_wins_and_carries_previous(tmp_path):
    led = make_ledger(tmp_path, clock=Clock(T0))
    rec, wrote = session_records.save_once(led.store, "equity_tier", "2026-12-01", {"tier": "SMALL", "streak": 1})
    assert wrote and rec["previous"] is None
    again, wrote = session_records.save_once(led.store, "equity_tier", "2026-12-01", {"tier": "MID"})
    assert not wrote and again["tier"] == "SMALL"
    nxt, wrote = session_records.save_once(led.store, "equity_tier", "2026-12-02", {"tier": "SMALL", "streak": 2})
    assert wrote and nxt["previous"]["session"] == "2026-12-01" and "previous" not in nxt["previous"]
    assert session_records.get(led.store, "equity_tier")["streak"] == 2
    with pytest.raises(ValueError):
        session_records.save_once(led.store, "equity_tier", "2026-11-30", {"tier": "SMALL"})
    assert json.loads(json.dumps(nxt))   # plain JSON
