"""Lead (security S-E3 on e5d4bce): every `# pragma: no cover - production wiring`
function reachable from the Friday sheet's commands runs UNMOCKED here; only the socket
is faked (a closed loopback port, so nothing is reached).

- ibkr_operator: _load_config, _build_settings, _build_alerts (init-orders-db, status),
  _build_client (a Friday verb that connects: refused on the closed port).
- ibkr_dress_rehearsal: rehearse() builds its own real IB via ib_api.make_ib.
- the bot start: broker_factory.make_broker(config) on the same environment.
Synthetic data only (U0000001, round numbers).
"""

from __future__ import annotations

import io
import json
import socket
from pathlib import Path

import pytest

from stock_agent.ibkr import ib_types
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_dress_rehearsal import _load, _restore_logging  # noqa: F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker  # noqa: F401

real_sdk = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")
WIRING_BUGS = ("AttributeError", "TypeError", "NameError", "ImportError", "KeyError")


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def env(tmp_path, monkeypatch):
    import os

    import stock_agent.config as cfgm

    for k in list(os.environ):
        if k.startswith(("IBKR_", "STOCK_", "DISCORD", "TELEGRAM")) or k == "BROKER":
            monkeypatch.delenv(k)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(cfgm, "_REPO_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    for k, v in {"BROKER": "ibkr", "STOCK_DATA_DIR": str(data), "IBKR_ACCOUNT": "U0000001",
                 "IBKR_EXPECTED_REGIME": "cash", "IBKR_PORT": str(_closed_port()),
                 "IBKR_CONNECT_TIMEOUT": "0.5"}.items():
        monkeypatch.setenv(k, v)
    return data


def _op(*argv):
    from stock_agent import ibkr_operator as op

    out = io.StringIO()
    code = op.main(["--by", "operator", *argv], out=out)       # no config, no factories
    body = json.loads(out.getvalue())
    assert not any(b in str(body.get("error") or "") for b in WIRING_BUGS), body
    return code, body


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_operator_init_and_status_unmocked(env):
    assert _op("init-orders-db")[0] == 0                           # _load_config + _build_alerts
    code, body = _op("status")                                     # _build_settings (e5d4bce: AttributeError)
    assert code == 0 and body["ok"], body
    assert body["result"]["write_interlock"]["state"] == wil.BOOTSTRAP


@real_sdk
@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_operator_connecting_verb_unmocked_is_refused_by_the_closed_port(env):
    assert _op("init-orders-db")[0] == 0
    code, body = _op("resolve-sell", "sa-sell-0001")               # _build_client: real make_broker(make_ib())
    assert code != 0 and not body["ok"]


@real_sdk
@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_operator_build_client_is_the_guarded_ibkr_client(env):
    from stock_agent import ibkr_operator as op
    from stock_agent.ibkr.client import IbkrClient

    c = op._build_client(op._load_config())
    try:
        assert isinstance(c, IbkrClient) and c._boundary_hooked    # RULING B seam verified on the real SDK
    finally:
        c.orders.close()


@real_sdk
@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_bot_start_make_broker_unmocked(env):
    from stock_agent import ibkr_operator as op
    from stock_agent.broker_factory import make_broker
    from stock_agent.ibkr.client import IbkrClient

    c = make_broker(op._load_config())
    try:
        assert isinstance(c, IbkrClient) and c._boundary_hooked
    finally:
        c.orders.close()


@real_sdk
@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_dress_rehearsal_unmocked_fails_cleanly_on_the_closed_port(env, capsys):
    wt = Path(__file__).resolve().parents[1]
    m = _load(wt)
    rc = m.main(["--data-dir", str(env)])
    out = capsys.readouterr().out
    assert rc == 1 and "RESULT FAIL" in out, out[-1500:]
    assert '"check": "connect"' in out and not any(b in out for b in WIRING_BUGS), out[-1500:]
    assert "U0000001" not in out


# ================================================================ security S-E1 / S-E2 (e5d4bce)

@pytest.mark.parametrize("state", [wil.CLEAN, wil.CLEARED])
def test_se1_a_proof_started_record_is_held_and_never_laundered(tmp_path, state):
    p = tmp_path / "x.write-interlock"
    rec = wil.write_state(p, state, epoch_id="0" * 15 + "1", init_complete=True)
    rec = wil.cas(p, rec["nonce"], state, expect=state, proof_started="2026-12-04T10:00:00+00:00")
    assert wil.read_state(p)[1] and "never finished" in wil.read_state(p)[1]
    before = p.read_bytes()
    for to in (wil.CLEAN, wil.CLEARED):
        with pytest.raises(RuntimeError):
            wil.cas(p, rec["nonce"], to, expect=state)
    assert p.read_bytes() == before
    held = wil.cas(p, rec["nonce"], wil.HELD, expect=state, why="audit (test)")
    assert held["proof_started"] == rec["proof_started"]


def test_se2_exception_text_never_reaches_status_or_pages():
    from stock_agent.broker import BrokerError
    from stock_agent.ibkr.session import exc_name

    e = RuntimeError("account F0000001 U0000009 balance 250000.00 orderId=900000")
    assert exc_name(e) == "RuntimeError"
    assert exc_name(OSError(111, "refused U0000009")) == "ConnectionRefusedError ECONNREFUSED"
    assert exc_name(BrokerError("timeout", "U0000009 x", path="ibkr:reqExecutions")) == \
        "BrokerError timeout ibkr:reqExecutions"


def test_se2_session_say_redacts_the_pinned_account():
    from tests.test_ibkr_equity import make

    _ib, c = make()
    got = []
    c.session.alert = lambda level, title, body, key: got.append((title, body))
    c.session._say("critical", f"t {c.settings.account}", f"body {c.settings.account} U0000009", "k-test")
    assert got and c.settings.account not in got[0][0] + got[0][1] and "U0000009" not in got[0][1]


@pytest.mark.parametrize("verb", [("approve-probe", "--symbol", "SPYX", "--con-id", "1000", "--primary-exchange",
                                   "ARCA", "--limit", "30", "--session", "2026-12-07",
                                   "--not-after", "2026-12-07T20:00:00+00:00"),
                                  ("declare-resubmit-off",), ("revoke-probe",), ("reset-cumulative",),
                                  ("clear-entry-freeze", "--proof", "checked at IBKR (test)")])
def test_se1_every_offline_verb_refuses_a_proof_started_record_naming_it(tmp_path, verb):
    from tests.test_ibkr_operator import Env

    env = Env(tmp_path)
    store = env.store()
    p = wil.interlock_path(store)
    rec = wil.write_state(p, wil.CLEAN, epoch_id="0" * 15 + "1", init_complete=True)
    wil.cas(p, rec["nonce"], wil.CLEAN, expect=wil.CLEAN, proof_started="2026-12-04T10:00:00+00:00")
    store.close()
    before = p.read_bytes()
    code, body = env("--by", "operator", *verb)
    assert code != 0 and "proof_started" in body["error"], body
    assert p.read_bytes() == before


@real_sdk
def test_the_factory_never_builds_a_live_client_without_its_config(env, monkeypatch):
    """Lead 29 Dec 2026: the margin and options vetoes read Config; a live-pinned client
    built with config None would skip them, so the factory refuses to build one. Paper is
    unchanged."""
    from stock_agent import ibkr_operator as op
    from stock_agent.broker_factory import make_broker

    monkeypatch.setenv("IBKR_ALLOW_LIVE", "true")
    monkeypatch.setenv("IBKR_EXPECTED_REGIME", "margin_no_borrow")
    import os
    with pytest.raises(ValueError, match="live IBKR client needs the configuration"):
        make_broker(None, environ=dict(os.environ))
    monkeypatch.setenv("IBKR_ALLOW_LIVE", "false")
    monkeypatch.setenv("IBKR_EXPECTED_REGIME", "cash")
    c = make_broker(None, environ=dict(os.environ))                  # paper: built as before
    c.orders.close()
    c = make_broker(op._load_config())                                # the bot's path: built as before
    c.orders.close()
