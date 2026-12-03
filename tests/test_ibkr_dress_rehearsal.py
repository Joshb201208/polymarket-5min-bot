"""scripts/ibkr_dress_rehearsal.py against the mini fake (a live account, synthetic ids):
it passes on a refusing adapter, writes nothing into the real data dir, never prints the
account id, and its tripwire fails the run if an order call reaches the socket layer."""

import importlib.util
from datetime import datetime, timezone
import os

import pytest
from pathlib import Path
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401


@pytest.fixture(autouse=True)
def _restore_logging():
    """main() installs process-wide redaction (root, handlers, lastResort, named loggers),
    which is right for the one-shot script; undo it so other tests see logging unchanged."""
    import logging

    loggers = [logging.getLogger(), *[lg for lg in logging.Logger.manager.loggerDict.values()
                                      if isinstance(lg, logging.Logger)]]
    saved = {id(t): (t, list(t.filters)) for lg in loggers for t in (lg, *lg.handlers)}
    last = logging.lastResort
    fmt = last.formatter if last is not None else None
    if last is not None:
        saved[id(last)] = (last, list(last.filters))
    yield
    for t, filters in saved.values():
        t.filters[:] = filters
    for lg in [logging.getLogger(), *[x for x in logging.Logger.manager.loggerDict.values()
                                      if isinstance(x, logging.Logger)]]:
        for t in (lg, *lg.handlers):
            if id(t) not in saved:
                t.filters[:] = [f for f in t.filters if type(f).__name__ != "_Filter"]
    if last is not None:
        last.setFormatter(fmt)


def _load(wt):
    spec = importlib.util.spec_from_file_location("dress", Path(wt) / "scripts/ibkr_dress_rehearsal.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("mode", ["fresh", "existing", "allow_live_env", "gate_bypassed", "lock_held",
                                  "timeout_refusal", "fault_refusal", "holding", "executions_none",
                                  "unproven_account"])
def test_dress(tmp_path, monkeypatch, capsys, mode):
    import stock_agent.ibkr.ib_api as ib_api

    holder = {}
    from tests.test_ibkr_equity import make

    def mk():
        ib, _c = make()
        holder["ib"] = ib
        return ib

    def mk2():
        ib = mk()
        ib.now = datetime.now(timezone.utc)  # the checker's client runs on the wall clock
        if mode == "holding":
            from tests.ibkr_mini_fake import Position
            from tests.test_ibkr_equity import stock

            ib.positions.append(Position("U0000001", stock("SPYX"), 10, 40.0))
        if mode == "unproven_account":  # gateway clock far off: a reporting-only account
            ib.now = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
        if mode == "executions_none":
            async def none(*_a, **_k):
                return None
            ib.reqExecutionsAsync = none
        return ib

    monkeypatch.setattr(ib_api, "make_ib", mk2)
    data = tmp_path / "data"
    data.mkdir()
    if mode == "existing":
        from stock_agent.ibkr.orders_store import SqliteOrderStore

        s = SqliteOrderStore(data / "ibkr_orders.sqlite3")
        s.close()
    pin = tmp_path / "account"
    pin.write_text("IBKR_ACCOUNT=U0000001\n")
    for k in list(os.environ):
        if k.startswith("IBKR_"):
            monkeypatch.delenv(k)
    from tests.test_ibkr_equity import _MARKER

    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", _MARKER["path"])   # the synthetic attested marker
    monkeypatch.setenv("IBKR_EXPECTED_REGIME", "cash")
    if mode == "allow_live_env":
        monkeypatch.setenv("IBKR_ALLOW_LIVE", "true")
    m = _load(Path.cwd())
    before = sorted(p.name for p in data.iterdir())
    if mode == "gate_bypassed":  # self-test: the tripwire must catch a send
        from stock_agent.ibkr.client import IbkrClient

        async def leaky(self, req, **kw):
            return self.ib.placeOrder(None, None)  # a guard regression that reaches the socket

        monkeypatch.setattr(IbkrClient, "submit_order", leaky)
    if mode in ("timeout_refusal", "fault_refusal"):  # not a deliberate guard refusal: FAIL
        from stock_agent.broker import BrokerError
        from stock_agent.ibkr.client import IbkrClient

        async def odd(self, req, **kw):
            if mode == "timeout_refusal":
                raise BrokerError("timeout", "IBKR read-only: (looks like the gate, but a timeout)")
            raise KeyError("programming fault")

        monkeypatch.setattr(IbkrClient, "submit_order", odd)
    held = None
    if mode == "lock_held":  # the bot is running: no storage read, no connect
        import fcntl

        held = (data / "agent.lock").open("a")
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    rc = m.main(["--data-dir", str(data), "--account-file", str(pin), "--timeout", "20"])
    out = capsys.readouterr().out
    print(out)
    keep = lambda names: sorted(n for n in names if not n.endswith(("-wal", "-shm")) and n != "agent.lock")
    assert keep(p.name for p in data.iterdir()) == keep(before)  # nothing created in the real dir
    assert holder.get("ib") is None or holder["ib"].placed == []
    assert "U0000001" not in out
    if mode == "gate_bypassed":
        assert "RESULT FAIL" in out and "reached the socket layer" in out and rc == 1
    elif mode == "lock_held":
        held.close()
        assert "RESULT FAIL" in out and "stop the bot first" in out and rc == 1
        assert "holder" not in dir() or "ib" not in holder  # never built an IB, never connected
    elif mode != "fresh" and mode != "existing" and mode != "allow_live_env":
        bad = {"timeout_refusal": '"check": "refusal.buy"', "fault_refusal": "not a guard refusal",
               "holding": '"check": "positions"', "executions_none": "reqExecutions gave no list answer",
               "unproven_account": '"check": "account.download"'}[mode]
        fails = [ln for ln in out.splitlines() if '"ok": false' in ln]
        assert "RESULT FAIL" in out and rc == 1 and any(bad in ln for ln in fails), fails
    else:
        assert "RESULT PASS" in out and rc == 0


def test_log_redaction_covers_last_resort_tracebacks_in_a_fresh_process(tmp_path):
    """Security: with no root handlers, a library .exception() whose traceback holds the
    account id goes to logging.lastResort; neither the message nor the traceback leaks."""
    import subprocess
    import sys

    code = (
        "import importlib.util, logging, sys\n"
        "spec = importlib.util.spec_from_file_location('dress', 'scripts/ibkr_dress_rehearsal.py')\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert logging.getLogger().handlers == []\n"
        "m.install_log_redaction(['U0000001'])\n"
        "lg = logging.getLogger('ib_async.wrapper')\n"
        "try:\n"
        "    raise ValueError('account U0000001 failed')\n"
        "except ValueError:\n"
        "    lg.exception('msg U0000001')\n"
        "logging.getLogger('late.logger').error('late U0000001', stack_info=True)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path.cwd(), timeout=60)
    assert r.returncode == 0, r.stderr
    assert "U0000001" not in r.stderr + r.stdout
    assert "msg [REDACTED]" in r.stderr and "ValueError" in r.stderr and "late [REDACTED]" in r.stderr
