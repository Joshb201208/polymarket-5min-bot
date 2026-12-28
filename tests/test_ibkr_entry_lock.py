"""Stage 2 item 8 (lead, 8 Dec 2026): the durable operator entry lock.

New entries only; exits keep working; set while the bot runs; durable across restarts;
released only by the audited operator verb. Synthetic data only.
"""

from __future__ import annotations

import fcntl
import io
import json
import os

import pytest

from stock_agent import ibkr_operator as op
from stock_agent.broker import BrokerError
from stock_agent.ibkr import entry_lock
from tests.test_ibkr_entry_fence import _client, _exit, admitted_test_entry  # noqa: F401 - item 6 admission
from tests.test_ibkr_equity import _gateway_marker, req, run  # noqa: F401 - the autouse gateway marker


def _lock(tmp_path, reason="pause entries"):
    return entry_lock.lock(entry_lock.path_for_db(tmp_path / "orders.sqlite3"), by="operator", reason_text=reason)


def _release(tmp_path, reason="checked"):
    return entry_lock.release(entry_lock.path_for_db(tmp_path / "orders.sqlite3"), by="operator", reason_text=reason)


def test_the_lock_refuses_new_entries_and_leaves_exits_working_on_a_running_client(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=2)
        _lock(tmp_path)                                                   # set while the bot runs
        with pytest.raises(BrokerError, match="locked by the operator.*not sent"):
            await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-locked-buy"))
        assert ib.placed == []
        await c.submit_order(_exit(qty=1))                                # the exit still goes
        assert len(ib.placed) == 1 and ib._trades[-1].order.action == "SELL"
        await c.aclose()
    run(go())


def test_the_lock_survives_a_restart_and_only_the_audited_release_clears_it(tmp_path, admitted_test_entry):
    """Item 6's pause grant is supplied as admitted, so the operator lock is the only hold here."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=0)
        _lock(tmp_path)
        await c.aclose()
        ib2, c2 = await _client(tmp_path, stage=2, lot=0)                 # restart / reconnect
        with pytest.raises(BrokerError, match="locked by the operator"):
            await c2.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-after-restart"))
        assert ib2.placed == []
        assert _release(tmp_path) == {"locked": False, "already": False}
        await c2.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-after-release"))
        assert len(ib2.placed) == 1
        await c2.aclose()
    run(go())
    rows = [json.loads(x) for x in (tmp_path / "orders.sqlite3.entry-lock.log").read_text().splitlines()]
    assert [r["event"] for r in rows] == ["lock", "release"]
    assert rows[1]["by"] == "operator" and rows[1]["reason"] == "checked" and "pause entries" in rows[1]["released"]


@pytest.mark.parametrize("content", [b"", b"not json", b"[]", b'{"by": 1}', b"x" * 5000])
def test_a_present_but_unreadable_lock_is_still_locked(tmp_path, content):
    p = entry_lock.path_for_db(tmp_path / "orders.sqlite3")
    p.write_bytes(content)
    assert "locked by the operator" in entry_lock.reason(p)


def test_a_stat_error_other_than_missing_is_locked(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(entry_lock.os, "lstat", boom)
    assert "could not be checked" in entry_lock.reason(tmp_path / "x.entry-lock")


@pytest.mark.parametrize("target", ["dangling", "a_valid_lock_record"])
def test_a_symlinked_lock_is_locked_and_never_followed(tmp_path, target):
    """Security F1: lstat + O_NOFOLLOW: a symlink at the lock path is present (locked) and
    its target is never read, dangling or not."""
    p = entry_lock.path_for_db(tmp_path / "orders.sqlite3")
    real = tmp_path / "elsewhere"
    if target != "dangling":
        real.write_text(json.dumps({"by": "operator", "at": "2026-12-28T00:00:00+00:00"}))
    os.symlink(real, p)
    assert entry_lock.reason(p) == "new entries are locked by the operator (lock record unreadable)"
    assert _lock(tmp_path, "again") == {"locked": True, "already": True}      # kept, and the bot reads it locked
    assert os.path.islink(p)


def test_lock_kept_raises_when_the_bot_would_not_read_it_locked(tmp_path, monkeypatch):
    """Security F1: the already-locked answer is only given after reason() reads it locked."""
    monkeypatch.setattr(entry_lock.os.path, "lexists", lambda path: True)    # gone between the checks
    with pytest.raises(RuntimeError, match="readback"):
        _lock(tmp_path, "again")


def test_lock_is_idempotent_and_never_overwrites_the_first_record(tmp_path):
    assert _lock(tmp_path, "first")["already"] is False
    assert _lock(tmp_path, "second")["already"] is True
    rec = json.loads(entry_lock.path_for_db(tmp_path / "orders.sqlite3").read_text())
    assert rec["reason"] == "first"
    assert oct(os.stat(entry_lock.path_for_db(tmp_path / "orders.sqlite3")).st_mode & 0o777) == "0o600"


def test_both_verbs_need_a_reason(tmp_path):
    with pytest.raises(ValueError):
        _lock(tmp_path, " ")
    with pytest.raises(ValueError):
        _release(tmp_path, "")


def test_the_client_has_no_write_or_release_path():
    import inspect

    from stock_agent.ibkr import client
    src = inspect.getsource(client)
    assert "entry_lock.lock(" not in src and "entry_lock.release(" not in src


class _Cfg:
    BROKER = "ibkr"

    def __init__(self, d):
        self.DATA_DIR = str(d)


def test_operator_verbs_run_while_the_bot_holds_agent_lock(tmp_path):
    (tmp_path / op.ORDER_DB).write_bytes(b"")
    (tmp_path / "agent.lock").write_text("")
    with open(tmp_path / "agent.lock") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)                     # the bot is running
        out = io.StringIO()
        assert op.main(["--by", "operator", "lock-entries", "--reason", "pause"], config=_Cfg(tmp_path), out=out) == 0
        assert json.loads(out.getvalue())["result"] == {"locked": True, "already": False}
        assert entry_lock.reason(entry_lock.path_for_db(tmp_path / op.ORDER_DB))
        out = io.StringIO()
        assert op.main(["--by", "operator", "release-entries", "--reason", "ok"], config=_Cfg(tmp_path), out=out) == 0
        assert json.loads(out.getvalue())["result"] == {"locked": False, "already": False}
    assert entry_lock.reason(entry_lock.path_for_db(tmp_path / op.ORDER_DB)) is None


def test_operator_verbs_refuse_without_a_reason_or_an_orders_db(tmp_path):
    out = io.StringIO()
    assert op.main(["--by", "operator", "lock-entries", "--reason", " "], config=_Cfg(tmp_path), out=out) == 2
    out = io.StringIO()
    assert op.main(["--by", "operator", "lock-entries", "--reason", "x"], config=_Cfg(tmp_path), out=out) == 3
    assert not entry_lock.path_for_db(tmp_path / op.ORDER_DB).exists()


def test_init_orders_db_refuses_over_a_lock_file():
    assert op.ORDER_DB + ".entry-lock" in op.INIT_REFUSES
