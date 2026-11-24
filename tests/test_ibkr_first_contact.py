"""IBKR first-contact read-only CLI over FakeGateway/FakeIbkr (lead ruling D; synthetic,
round numbers). The wrapper refuses every write, the account is never printed, and any
STOP row exits 2."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from stock_agent.ibkr import first_contact as fc
from tests.fakes.clock import SimClock
from tests.fakes.ibkr import FakeGateway, FakeIbkr, write_gateway_marker

try:
    from ib_async import BarData, OptionComputation  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    from stock_agent.ibkr.ib_types import BarData, OptionComputation  # type: ignore[attr-defined]

ACCT = "U0000001"
EXP = date(2026, 12, 18)


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock = SimClock.at_et(2026, 11, 24, 10, 0)
    gw = FakeGateway(clock, cash=10_000.0, account=ACCT)
    spy = gw.add_stock("SPY", primary="ARCA")
    gw.price(spy, 600.00, 600.02)
    xsp = gw.add_index("XSP")
    gw.price(xsp, 60.00, 60.02)
    for r in ("C", "P"):
        c = gw.add_option("XSP", EXP, 60, r)
        gw.price(c, 1.00, 1.10)
        gw.set_greeks(c, impliedVol=0.2, delta=0.5 if r == "C" else -0.5, optPrice=1.05, pvDividend=0.0,
                      gamma=0.1, vega=0.1, theta=-0.1, undPrice=60.0)
    sp = gw.add_option("SPY", EXP, 600, "P")
    gw.price(sp, 10.00, 10.10)
    gw.set_greeks(sp, impliedVol=0.2, delta=-0.5, optPrice=10.05, pvDividend=0.0, gamma=0.1, vega=0.1,
                  theta=-0.1, undPrice=600.0)
    day = date(2025, 11, 1)
    bars = [BarData(date=(day + timedelta(days=i)).strftime("%Y%m%d"), close=100.0) for i in range(250)]
    for what in ("TRADES", "OPTION_IMPLIED_VOLATILITY"):
        gw.set_bars(xsp, what, bars)
    gw.set_bars(spy, "ADJUSTED_LAST", bars)
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", write_gateway_marker(tmp_path / "ibkr-health"))
    return clock, gw


def _settings(**kw):
    import os

    base = dict(account=ACCT, client_id=17, mode_file=os.environ["IBKR_GATEWAY_MODE_FILE"], tick_wait=0)
    base.update(kw)
    return fc.Settings(**base)


def _run(world, **kw):
    clock, gw = world
    ib = FakeIbkr(gw)
    rep = asyncio.run(fc.run_checks(ib, _settings(**kw), now=clock.now))
    return rep, ib, gw


def _status(rep, step, refs=None):
    return [r.status for r in rep.rows if r.step == step and (refs is None or refs in r.refs)]


def test_wrapper_refuses_every_write_and_unlisted_call():
    ib = fc.ReadOnlyIb(object())
    for name in ("placeOrder", "cancelOrder", "whatIfOrderAsync", "exerciseOptions", "reqGlobalCancel",
                 "reqAccountUpdatesMulti", "client"):
        with pytest.raises(fc.WriteRefused):
            getattr(ib, name)
    with pytest.raises(fc.WriteRefused):
        ib.anything = 1
    assert not ({"placeOrder", "cancelOrder", "whatIfOrderAsync", "exerciseOptions"} & fc.ALLOWED)


def test_a_healthy_read_only_run_sends_nothing_and_never_prints_the_account(world, capsys):
    rep, ib, gw = _run(world)
    assert ib.readonly is True and not gw.orders and not gw.what_if_requests
    assert not rep.stopped, rep.lines()
    for step in ("S1", "S2", "S6", "S7", "S8", "S9", "S13"):
        assert _status(rep, step) and set(_status(rep, step)) == {"PASS"}, (step, rep.lines())
    assert set(_status(rep, "S10")) == {"PASS"}, rep.lines()
    assert set(_status(rep, "S11")) == {"PASS"}, rep.lines()
    assert set(_status(rep, "S15")) == {"MANUAL"}
    text = "\n".join(rep.lines())
    assert ACCT not in text and fc.fingerprint(ACCT) in text
    assert "10000" not in text.replace(",", "")  # no balances, only tag names


def test_main_exit_codes_and_scrubbed_output(world, monkeypatch, capsys):
    clock, gw = world
    monkeypatch.setenv("IBKR_ACCOUNT", ACCT)
    monkeypatch.setattr(fc, "run_checks", lambda ib, s: _fixed(fc.Report(rows=[fc.Row("S2", "E-1", "PASS", ACCT)])))
    assert fc.main(["--tick-wait", "0"], ib_factory=lambda: None) == 0
    assert ACCT not in capsys.readouterr().out
    monkeypatch.setattr(fc, "run_checks", lambda ib, s: _fixed(fc.Report(rows=[fc.Row("S4", "E-3", "FAIL")])))
    assert fc.main([], ib_factory=lambda: None) == 1
    monkeypatch.setattr(fc, "run_checks", lambda ib, s: _fixed(fc.Report(rows=[fc.Row("S7", "E-11", "STOP")])))
    assert fc.main([], ib_factory=lambda: None) == 2


async def _fixed(rep):
    return rep


@pytest.mark.parametrize("cid", [0, 90])
def test_reserved_client_ids_stop_before_connecting(world, cid):
    rep, ib, _ = _run(world, client_id=cid)
    assert rep.exit_code() == 2 and not ib.isConnected()


def test_missing_pin_and_non_loopback_stop(world):
    assert _run(world, account="")[0].exit_code() == 2
    assert _run(world, host="10.0.0.1")[0].exit_code() == 2


def test_pin_mismatch_stops(world):
    rep, *_ = _run(world, account="U0000002")
    assert rep.exit_code() == 2 and _status(rep, "S2") == ["STOP"]
    assert "U0000002" not in "\n".join(rep.lines())


def test_an_existing_bot_order_stops(world):
    from tests.fakes.ibkr import FakeIbkr as _F

    clock, gw = world
    other = _F(gw)
    asyncio.run(other.connectAsync("127.0.0.1", 4001, clientId=18))
    from stock_agent.ibkr.ib_types import Order

    spy = gw.stock("SPY")
    other.placeOrder(spy, Order(action="BUY", totalQuantity=1, orderType="LMT", lmtPrice=500.0, tif="DAY",
                                orderRef="sa-buy-0001", account=ACCT, transmit=True))
    rep, *_ = _run(world)
    assert _status(rep, "S7") == ["STOP"] and rep.exit_code() == 2


def test_clock_skew_beyond_30_s_stops(world):
    clock, gw = world
    rep, *_ = _run(world)
    ib = FakeIbkr(gw)
    rep = asyncio.run(fc.run_checks(ib, _settings(), now=lambda: clock.now() + timedelta(seconds=60)))
    assert _status(rep, "S3") == ["STOP"] and rep.exit_code() == 2


def test_missing_history_fails_without_stopping(world):
    clock, gw = world
    gw.set_bars(gw.stock("SPY"), "ADJUSTED_LAST", [])
    rep, *_ = _run(world)
    assert "FAIL" in _status(rep, "S13") and rep.exit_code() == 1


def test_never_imported_at_boot():
    import subprocess
    import sys

    code = "import sys, stock_agent.scheduler, stock_agent.ibkr; print('stock_agent.ibkr.first_contact' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.stdout.strip().splitlines()[-1] == "False", out.stderr[-500:]
