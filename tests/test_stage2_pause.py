from __future__ import annotations

from datetime import timedelta
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from stock_agent import stage2_pause as p
from stock_agent.broker import BrokerError
from stock_agent.ibkr import stage2_envelope, write_interlock
from stock_agent.ibkr.client import IbkrClient
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.scheduler import StockAgentScheduler
from tests.ibkr_mode_pin_shim import bound_test_envelope


@pytest.fixture
def operator(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    epoch = root / "data-ibkr-stage2-2027-01-04"
    epoch.mkdir()
    (root / "data").mkdir()
    monkeypatch.setattr(p, "ROOT", root)
    monkeypatch.setattr(p, "_stopped", lambda: None)
    cfg = SimpleNamespace(BROKER="ibkr", DATA_DIR=epoch, IBKR_ENTRY_STAGE="2")

    def run(action, *args, config=cfg):
        if action == "release" and not args:
            args = ("--expires", (p._now() + timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        if action == "install-hold":
            args = ("--install-id", "reviewed-install", *args)
        return p.main(["--epoch", str(epoch), "--by", "operator", action, *args], config=config)

    return epoch, run, cfg


def _stage2(epoch):
    store = SqliteOrderStore(epoch / p.ORDER_DB)
    try:
        store.fence_operator(by="operator", at=p._now(),
                             envelope=stage2_envelope.to_dict(bound_test_envelope(1)))
        store.fence_operator(by="operator", at=p._now(), set_stage=2)
    finally:
        store.close()


def test_fresh_epoch_is_durably_held_at_scheduler_and_broker_but_exit_is_unaffected(operator):
    epoch, _, cfg = operator
    scheduler = SimpleNamespace(config=cfg)
    assert StockAgentScheduler._manually_paused(scheduler)
    # Even lowering config in the named Stage 2 epoch cannot let a Stage 1 probe through.
    assert p.hold_reason(epoch, 1)
    client = SimpleNamespace(
        settings=SimpleNamespace(entry_stage=2),
        orders=SimpleNamespace(_hw=epoch / (p.ORDER_DB + ".hw")),
        session=SimpleNamespace(connection_generation=1, write_mode_reason=lambda **_: None),
        _post_probe_lost=lambda: None, _release_held=lambda: None, _arm_gen_bound=False,
        _rearm_wire_veto=lambda op, **_: None,  # not a re-armed run (R3 veto inert)
    )
    with pytest.raises(BrokerError, match="Stage 2 entries held"):
        IbkrClient._socket_gate(client, 1, "submit", risk_reducing=False)
    IbkrClient._socket_gate(client, 1, "submit", risk_reducing=True)
    assert not list(epoch.iterdir())  # readers do not initialize or repair the stores


def test_adopt_is_explicit_stopped_and_never_uses_an_absent_global_path(operator, monkeypatch):
    epoch, run, _ = operator
    global_pause, epoch_pause = p._markers(epoch)
    global_pause.write_text("operator-inherited")
    old_inode = global_pause.stat().st_ino
    assert run("install-hold") == 1
    assert global_pause.read_text() == "operator-inherited"
    real = os.replace
    snapshots = []

    def observe(src, dst):
        if dst == global_pause:
            snapshots.append(global_pause.read_text())
        real(src, dst)
        assert global_pause.exists()

    monkeypatch.setattr(os, "replace", observe)
    assert run("install-hold", "--adopt-existing") == 0
    assert snapshots == ["operator-inherited"]
    assert global_pause.stat().st_ino != old_inode
    assert epoch_pause.exists()
    assert p._origin(epoch)["markers"]["global"] == p._fingerprint(global_pause)
    assert run("install-hold", "--adopt-existing") == 1


def test_adoption_refuses_a_running_writer(operator, monkeypatch):
    epoch, run, _ = operator
    global_pause, _ = p._markers(epoch)
    global_pause.write_text("operator-inherited")

    def running():
        raise p.Refused("running")

    monkeypatch.setattr(p, "_stopped", running)
    assert run("install-hold", "--adopt-existing") == 1
    assert global_pause.read_text() == "operator-inherited"
    assert not (epoch / p.ORIGIN).exists()


def test_release_is_audited_repeat_refused_hold_revokes_and_restores(operator, capsys):
    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    assert run("release") == 0
    assert not p.hold_reason(epoch, 2)
    assert p.hold_reason(epoch, 1)
    assert not any(m.exists() for m in p._markers(epoch))
    grant = p._record(epoch / p.GRANT)
    assert p._record(epoch / (".stage2-pause-audit-" + grant["operation"]))["event"] == "release-prepared"
    assert run("release") == 1
    assert p._record(epoch / p.GRANT) == grant   # a repeat does not change or extend the grant
    capsys.readouterr()
    assert run("hold") == 0
    assert capsys.readouterr().out.splitlines() == [
        "STAGE2 DURABLE HOLD PASS", "READ BACK OPEN ORDERS AND POSITIONS AFTER HOLD.",
    ]
    assert run("hold") == 0
    assert p.hold_reason(epoch, 2) and all(m.exists() for m in p._markers(epoch))
    assert p._record(next(epoch.glob(".stage2-pause-revoked-*"))) == grant
    assert run("release") == 0   # a fresh release from audited HOLD, not a renewal


@pytest.mark.parametrize("reason", ["missing", "stage1", "invalid", "config_stage1"])
def test_missing_invalid_or_wrong_stage_refuses_without_marker_change(operator, reason):
    epoch, run, cfg = operator
    assert run("install-hold") == 0
    if reason in {"stage1", "invalid"}:
        store = SqliteOrderStore(epoch / p.ORDER_DB)
        try:
            if reason == "invalid":
                store._db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1, '{}', '')")
        finally:
            store.close()
    if reason == "config_stage1":
        _stage2(epoch)
        cfg.IBKR_ENTRY_STAGE = "1"
    before = [p._fingerprint(m) for m in p._markers(epoch)]
    assert run("release") != 0
    assert [p._fingerprint(m) for m in p._markers(epoch)] == before
    assert p.hold_reason(epoch, 2)


@pytest.mark.parametrize("change", ["touch", "replace", "edit"])
def test_global_provenance_must_still_match(operator, change):
    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    g, e = p._markers(epoch)
    if change == "touch":
        os.utime(g, ns=(g.stat().st_atime_ns, g.stat().st_mtime_ns + 1_000_000))
    elif change == "replace":
        new = g.with_name("operator-pause")
        new.write_bytes(g.read_bytes())
        new.replace(g)
    else:
        g.write_text("operator renewed the pause")
    before = p._fingerprint(g), p._fingerprint(e)
    assert run("release") == 1
    assert (p._fingerprint(g), p._fingerprint(e)) == before
    assert run("hold") == 0
    assert run("release") == 1  # hold must never adopt the changed marker


def test_deploy_lock_contention_and_wrong_data_dir_write_nothing(operator, tmp_path):
    epoch, run, _ = operator
    old = tmp_path / "data-ibkr-2026-12-11"
    old.mkdir()
    cfg = SimpleNamespace(BROKER="ibkr", DATA_DIR=old, IBKR_ENTRY_STAGE="2")
    assert run("release", config=cfg) == 1
    assert run("hold", config=cfg) == 4
    assert not list(old.iterdir()) and not list(epoch.iterdir())
    with p._lock(tmp_path / "data" / "deploy.lock"):
        assert run("release") == 1
        assert run("hold") == 4
    assert not list(epoch.iterdir())


def test_real_process_exit_between_unlinks_is_held_then_hold_repairs(operator, monkeypatch):
    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    global_pause, epoch_pause = p._markers(epoch)
    pid = os.fork()
    if pid == 0:
        delete = Path.unlink

        def between(path, *args, **kwargs):
            if path == epoch_pause:
                os._exit(79)
            return delete(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", between)
        os._exit(run("release"))
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 79
    assert not global_pause.exists() and epoch_pause.exists()
    assert not (epoch / p.GRANT).exists() and p.hold_reason(epoch, 2)
    assert run("release") != 0
    # Hold does not consult the store or write-interlock mutex, even when damaged.
    (epoch / p.ORDER_DB).write_bytes(b"damaged")
    mutex = write_interlock.mutex_path(p._interlock(epoch))
    mutex.unlink()
    mutex.mkdir()
    (epoch / p.GRANT).mkdir()
    assert run("hold") == 0
    assert global_pause.exists() and epoch_pause.exists() and p.hold_reason(epoch, 2)


def test_no_grant_even_after_both_unlinks_before_commit(operator, monkeypatch):
    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    publish = p._publish

    def interrupt(path, *args, **kwargs):
        if path == epoch / p.GRANT:
            assert not any(m.exists() for m in p._markers(epoch))
            assert p.hold_reason(epoch, 2)
            raise OSError("injected")
        return publish(path, *args, **kwargs)

    monkeypatch.setattr(p, "_publish", interrupt)
    assert run("release") == 4
    assert all(m.exists() for m in p._markers(epoch)) and p.hold_reason(epoch, 2)


def test_broker_cannot_admit_on_a_visible_grant_before_release_finishes(operator, monkeypatch):
    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    publish = p._publish
    verdicts = []

    def interrupt(path, *args, **kwargs):
        publish(path, *args, **kwargs)
        if path == epoch / p.GRANT:
            assert not p.hold_reason(epoch, 2)  # discovery can see the new name
            reader = threading.Thread(target=lambda: verdicts.append(p.broker_hold_reason(
                SimpleNamespace(_hw=epoch / (p.ORDER_DB + ".hw")), SimpleNamespace(entry_stage=2))))
            reader.start()
            reader.join(2)
            assert not reader.is_alive()
            raise OSError("injected post-rename failure")

    monkeypatch.setattr(p, "_publish", interrupt)
    assert run("release") == 4
    assert verdicts == [p.HELD] and p.hold_reason(epoch, 2)


def test_expiry_boot_change_and_fresh_marker_veto(operator, monkeypatch, tmp_path):
    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    expires = (p._now() + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert run("release", "--expires", expires) == 1
    assert run("release") == 0
    grant = p._record(epoch / p.GRANT)
    with monkeypatch.context() as mp:
        mp.setattr(p, "_clock", lambda: grant["mono_end"])
        assert p.hold_reason(epoch, 2)
    other_boot = tmp_path / "different_boot"
    other_boot.write_text("a new boot")
    with monkeypatch.context() as mp:
        mp.setattr(p, "BOOT_ID", other_boot)
        assert p.hold_reason(epoch, 2)
    for path in p._markers(epoch):
        path.symlink_to(tmp_path / "nonexistent")
        assert p.hold_reason(epoch, 2)
        path.unlink()
    assert not p.hold_reason(epoch, 2)
