"""IBKR first-contact read-only CLI over FakeGateway/FakeIbkr (lead ruling D; synthetic,
round numbers). The wrapper refuses every write, the account is never printed, and any
STOP row exits 2."""

from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta

import pytest

from stock_agent.ibkr import first_contact as fc
from tests.fakes.clock import SimClock
from tests.fakes.ibkr import FakeGateway, FakeIbkr, IbkrBehaviour, write_gateway_marker

try:
    from ib_async import BarData, OptionComputation  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    from stock_agent.ibkr.ib_types import BarData, OptionComputation  # type: ignore[attr-defined]

ACCT = "U0000001"
EXP = date(2026, 12, 18)


def _build(tmp_path, monkeypatch, cash=10_000.0):
    clock = SimClock.at_et(2026, 11, 24, 10, 0)
    # prefixed ledger names ($LEDGER-CashBalance ...): the real pinned stream's form (29 Dec probe)
    gw = FakeGateway(clock, cash=cash, account=ACCT, behaviour=IbkrBehaviour(ledger_prefix=True))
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


@pytest.fixture
def world(tmp_path, monkeypatch):
    return _build(tmp_path, monkeypatch)


def _settings(**kw):
    import os

    base = dict(account=ACCT, client_id=17, mode_file=os.environ["IBKR_GATEWAY_MODE_FILE"], tick_wait=0,
                step_timeout=0.3, completed_timeout=0.3, deadline_s=30, clock_gap_s=0)
    base.update(kw)
    return fc.Settings(**base)


def _run(world, wrap=None, sink=None, **kw):
    clock, gw = world
    ib = FakeIbkr(gw)
    raw = wrap(ib) if wrap else ib
    rep = asyncio.run(fc.run_checks(raw, _settings(**kw), now=clock.now, sink=sink))
    return rep, ib, gw


# The only wall-clock text in a report: S1's connect duration and S3's per-sample round trip
# (real time.monotonic). Two runs compared row for row differ there under CPU load.
_TIMINGS = re.compile(r"(?<=connected read-only \()\d+\.\d+ s(?=\))|(?<=round trip )\d+\.\d+ s")


def _without_timings(lines):
    return [_TIMINGS.sub("<t> s", line) for line in lines]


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
    assert not {r.status for r in rep.rows} & {"TIMEOUT", "NOT_CHECKED"}
    assert {r.step for r in rep.rows if r.status == "FAIL"} <= {"S12"}  # the fake sends no tick 106
    for step in ("S1", "S2", "S6", "S7", "S8", "S9", "S13"):
        assert _status(rep, step) and set(_status(rep, step)) == {"PASS"}, (step, rep.lines())
    assert set(_status(rep, "S10")) == {"PASS"}, rep.lines()
    assert set(_status(rep, "S11")) == {"PASS"}, rep.lines()
    assert set(_status(rep, "S15")) == {"MANUAL"}
    text = "\n".join(rep.lines())
    assert ACCT not in text and fc.fingerprint(ACCT) not in text  # neither id nor fingerprint
    assert "10000" not in text.replace(",", "")  # no balances, only tag names


def test_main_exit_codes_and_scrubbed_output(world, monkeypatch, capsys):
    clock, gw = world
    monkeypatch.setenv("IBKR_ACCOUNT", ACCT)
    monkeypatch.setattr(fc, "run_checks", lambda ib, s, **kw: _fixed(fc.Report(rows=[fc.Row("S2", "E-1", "PASS", ACCT)])))
    assert fc.main(["--tick-wait", "0"], ib_factory=lambda: None) == 0
    assert ACCT not in capsys.readouterr().out
    monkeypatch.setattr(fc, "run_checks", lambda ib, s, **kw: _fixed(fc.Report(rows=[fc.Row("S4", "E-3", "FAIL")])))
    assert fc.main([], ib_factory=lambda: None) == 1
    monkeypatch.setattr(fc, "run_checks", lambda ib, s, **kw: _fixed(fc.Report(rows=[fc.Row("S7", "E-11", "STOP")])))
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
    assert [x for x in _status(rep, "S3") if x != "NOTE"] == ["STOP"] and rep.exit_code() == 2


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


# ------------------------------------------------------------------ live fixes 2026-12-03


class _Wrap:
    """Passes everything to the fake, except chosen async calls, which never answer
    (optionally after emitting an error), and an optional accountValues/summary filter."""

    def __init__(self, ib, hang=(), error_on=None, drop_tags=()):
        self._ib, self._hang, self._error_on, self._drop = ib, set(hang), error_on or {}, set(drop_tags)
        self.calls = []

    def __getattr__(self, name):
        real = getattr(self._ib, name)
        if name == "reqMktData":                    # the fake has no generic tick 106: supply IV
            def mkt(*a, **k):
                t = real(*a, **k)
                return t if fc._finite(getattr(t, "impliedVolatility", None)) else \
                    type("T", (), {"impliedVolatility": 0.2})()
            return mkt
        if name in self._hang:
            async def never(*a, **k):
                self.calls.append(name)
                if name in self._error_on:
                    code, msg = self._error_on[name]
                    self._ib.errorEvent.emit(-1, code, msg, None)
                await asyncio.Event().wait()
            return never
        if name in ("accountValues", "accountSummaryAsync") and self._drop:
            if name == "accountValues":
                return lambda *a, **k: [v for v in real(*a, **k) if v.tag not in self._drop]

            async def summ(*a, **k):
                return [v for v in await real(*a, **k) if v.tag not in self._drop]
            return summ
        return real


STEP_OF = {
    "accountSummaryAsync": "S5", "reqPositionsAsync": "S6",
    "reqAllOpenOrdersAsync": "S7", "reqExecutionsAsync": "S8", "reqCompletedOrdersAsync": "S8",
    "reqContractDetailsAsync": "S9", "qualifyContractsAsync": "S13", "reqHistoricalDataAsync": "S13",
    "reqSecDefOptParamsAsync": "S10", "reqTickersAsync": "S11",
}


@pytest.mark.parametrize("name", sorted(STEP_OF))
def test_a_request_that_never_answers_times_out_and_the_run_still_completes(world, name):
    import time as _t

    t0 = _t.monotonic()
    rep, ib, gw = _run(world, wrap=lambda ib: _Wrap(ib, hang={name}))
    assert _t.monotonic() - t0 < 20
    step = STEP_OF[name]
    hit = [r for r in rep.rows if r.step == step and r.status == "TIMEOUT"]
    assert hit and all("unanswered" in r.detail or "deadline" in r.detail for r in hit), rep.lines()
    assert rep.exit_code() == 1 and not gw.orders and not gw.what_if_requests
    assert _status(rep, "S14") and set(_status(rep, "S15")) == {"MANUAL"}  # the report is complete
    assert ib.isConnected() is False


def test_connect_that_never_answers_stops_without_hanging(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, hang={"connectAsync"}))
    s1 = [r for r in rep.rows if r.step == "S1"]
    assert [r.status for r in s1] == ["STOP"] and "unanswered" in s1[0].detail and rep.exit_code() == 2
    assert rep.rows[-1].step == "S14"                    # error codes still reported after an early end


def test_spy_option_query_is_fully_specified_and_history_runs_before_it(world):
    seen = []

    class Spy(_Wrap):
        def __getattr__(self, name):
            real = super().__getattr__(name)
            if name in ("reqContractDetailsAsync", "reqHistoricalDataAsync"):
                async def rec(*a, **k):
                    seen.append((name, a[0] if a else None, k.get("timeout")))
                    return await real(*a, **k)
                return rec
            return real

    rep, *_ = _run(world, wrap=lambda ib: Spy(ib))
    spy_opts = [c for n, c, _ in seen if n == "reqContractDetailsAsync" and c.secType == "OPT" and c.symbol == "SPY"]
    assert spy_opts and all(c.lastTradeDateOrContractMonth and c.strike and c.right == "P"
                            and c.exchange == "SMART" and c.tradingClass == "SPY" for c in spy_opts)
    names = [n if n != "reqContractDetailsAsync" or c.secType != "OPT" else "opt" for n, c, _ in seen]
    assert names.index("opt") > max(i for i, n in enumerate(names) if n == "reqHistoricalDataAsync")
    assert all(t is not None and t > 0 for n, _, t in seen if n == "reqHistoricalDataAsync")  # ib_async cancels


def test_a_hung_spy_option_request_cannot_starve_s13(world):
    class SlowOpt(_Wrap):
        def __getattr__(self, name):
            real = super().__getattr__(name)
            if name == "reqContractDetailsAsync":
                async def maybe(c, *a, **k):
                    if c.secType == "OPT" and c.symbol == "SPY":
                        await asyncio.Event().wait()
                    return await real(c, *a, **k)
                return maybe
            return real

    rep, *_ = _run(world, wrap=lambda ib: SlowOpt(ib))
    assert set(_status(rep, "S13")) == {"PASS"} and len(_status(rep, "S13")) == 3, rep.lines()
    assert "TIMEOUT" in _status(rep, "S10", "route pin")


def test_read_only_321_on_completed_orders_is_not_checked_and_executions_stay_separate(world):
    msg = "Error validating request.-'bW' : cause - The API interface is currently in Read-Only mode."
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, hang={"reqCompletedOrdersAsync"},
                                                 error_on={"reqCompletedOrdersAsync": (321, msg)}))
    rows = {r.refs: r for r in rep.rows if r.step == "S8"}
    assert rows["D-7"].status == "PASS" and "execution" in rows["D-7"].detail
    assert rows["FK-5"].status == "NOT_CHECKED" and "read-only API mode" in rows["FK-5"].detail
    assert "321" in rows["FK-5"].detail and "Read-Only mode" not in "\n".join(rep.lines())  # codes only
    assert rep.exit_code() == 3 and 321 in [c for c, _ in rep.errors]


def test_completed_orders_silence_without_321_is_a_timeout_not_a_pass(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, hang={"reqCompletedOrdersAsync"}))
    assert _status(rep, "S8", "FK-5") == ["TIMEOUT"] and rep.exit_code() == 1


def test_s4_never_resubscribes_and_proves_freshness(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, hang={"reqAccountUpdatesAsync"}))
    s4 = [r for r in rep.rows if r.step == "S4"]
    assert s4[0].status == "PASS" and "connect-time subscription" in s4[0].detail
    assert any(r.status == "PASS" and r.detail.startswith("freshness") for r in s4)
    assert rep.exit_code() == 0, rep.lines()


def test_no_account_values_after_connect_is_a_timeout(world):
    class Empty(_Wrap):
        def __getattr__(self, name):
            return (lambda *a, **k: []) if name == "accountValues" else super().__getattr__(name)

    rep, *_ = _run(world, wrap=lambda ib: Empty(ib))
    assert _status(rep, "S4") == ["TIMEOUT"] and rep.exit_code() == 1


LEDGER = ("$LEDGER-CashBalance", "$LEDGER-TotalCashBalance", "$LEDGER-ExchangeRate")


def test_absent_ledger_on_an_unfunded_account_is_not_checked_and_says_why(tmp_path, monkeypatch):
    w = _build(tmp_path, monkeypatch, cash=0.0)
    rep, *_ = _run(w, wrap=lambda ib: _Wrap(ib, drop_tags=LEDGER))
    row = next(r for r in rep.rows if r.refs == "SG-01A")
    assert row.status == "NOT_CHECKED" and "unfunded" in row.detail
    fx = [r for r in rep.rows if r.refs == "I17 FX" and "ExchangeRate" in r.detail]
    assert fx[0].status == "NOT_CHECKED" and "same cause" in fx[0].detail


def test_absent_ledger_on_a_funded_account_is_a_real_gap(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, drop_tags=LEDGER))
    row = next(r for r in rep.rows if r.refs == "SG-01A")
    assert row.status == "FAIL" and "real gap" in row.detail and rep.exit_code() == 1


def test_absent_exchange_rate_on_a_usd_only_ledger_is_not_checked_not_a_gap(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, drop_tags={"$LEDGER-ExchangeRate"}))
    assert next(r for r in rep.rows if r.refs == "SG-01A").status == "PASS"
    fx = next(r for r in rep.rows if r.refs == "I17 FX" and "ExchangeRate" in r.detail)
    assert fx.status == "NOT_CHECKED" and "single-currency" in fx.detail


def test_absent_exchange_rate_with_foreign_cash_is_a_real_gap(world):
    clock, gw = world
    gw.set_fx("SGD", 0.75)
    gw.cash["SGD"] = 1000.0
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, drop_tags={"$LEDGER-ExchangeRate"}))
    fx = next(r for r in rep.rows if r.refs == "I17 FX" and "ExchangeRate" in r.detail)
    assert fx.status == "FAIL" and "SGD" in fx.detail


class _Val:
    def __init__(self, account, tag, value, currency):
        self.account, self.tag, self.value, self.currency = account, tag, value, currency


def _real_ledger(account, label="PINNED"):
    """The 29 Dec real pinned stream's per-currency ledger keys (USD and BASE)."""
    keys = ("CashBalance", "TotalCashBalance", "ExchangeRate", "RealCurrency", "Currency")
    return [_Val(account, f"$LEDGER-{k}", "1.00" if k == "ExchangeRate" else "10000", cur)
            for k in keys for cur in ("USD", "BASE")]


def _sg01a(values, summ):
    rep = fc.Report()
    fc._ledger(rep, values, summ, ACCT)
    return {r.refs: r for r in rep.rows}


MONEY = [_Val(ACCT, "NetLiquidation", "10000", "USD"), _Val(ACCT, "TotalCashValue", "10000", "USD")]


def test_sg01a_reads_the_pinned_streams_exact_prefixed_cash_balance_key():
    rows = _sg01a(MONEY + _real_ledger(ACCT), None)
    assert rows["SG-01A"].status == "PASS" and "BASE, USD" in rows["SG-01A"].detail
    assert rows["I17 FX"].status == "PASS"


def test_sg01a_never_counts_bare_names_as_the_ledger():
    bare = [_Val(ACCT, "CashBalance", "10000", "USD"), _Val(ACCT, "ExchangeRate", "1.00", "USD")]
    assert _sg01a(MONEY + bare, []).get("SG-01A").status == "FAIL"


def test_sg01a_never_accepts_all_labelled_summary_rows_as_the_pinned_accounts():
    summ = MONEY + [_Val("All", v.tag, v.value, v.currency) for v in _real_ledger(ACCT)]
    rows = _sg01a(MONEY, summ)
    assert rows["SG-01A"].status == "FAIL" and "real gap" in rows["SG-01A"].detail


def test_sg01a_never_takes_another_accounts_stream_rows():
    rows = _sg01a(MONEY + _real_ledger("U0000002"), [])
    assert rows["SG-01A"].status == "FAIL"


def test_rows_stream_as_produced_and_a_killed_run_leaves_evidence(world):
    clock, gw = world
    got = []

    async def killed():
        ib = _Wrap(FakeIbkr(gw), hang={"reqPositionsAsync"})
        task = asyncio.ensure_future(fc.run_checks(ib, _settings(step_timeout=60, deadline_s=600),
                                                   now=clock.now, sink=got.append))
        await asyncio.sleep(0.5)
        task.cancel()                       # the runner's kill
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(killed())
    assert [ln.split()[1] for ln in got][:4] == ["S0", "S0", "S1", "S2"] and any(" S5 " in ln for ln in got)
    assert all(ACCT not in ln and fc.fingerprint(ACCT) not in ln for ln in got)


def test_run_deadline_turns_the_rest_into_timeouts_with_every_row_present(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, hang={"reqExecutionsAsync"}), step_timeout=2,
                   deadline_s=1.0)
    assert any("deadline" in r.detail for r in rep.rows if r.status == "TIMEOUT"), rep.lines()
    assert _status(rep, "S14") and rep.exit_code() == 1


def test_main_streams_each_row_flushed_and_prints_the_rest(world, monkeypatch, capsys):
    clock, gw = world
    monkeypatch.setenv("IBKR_ACCOUNT", ACCT)
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", _settings().mode_file)
    real_run = fc.run_checks
    monkeypatch.setattr(fc, "run_checks", lambda ib, s, **kw: real_run(ib, s, now=clock.now, **kw))
    flushed = []
    real_print = print
    monkeypatch.setattr("builtins.print", lambda *a, **k: (flushed.append(k.get("flush")), real_print(*a, **k)))
    code = fc.main(["--tick-wait", "0", "--step-timeout", "0.3", "--deadline", "30"],
                   ib_factory=lambda: _Wrap(FakeIbkr(gw)))
    out = capsys.readouterr().out.splitlines()
    assert code == 0 and out[-1] == "RESULT PASS (exit 0)" and all(flushed)
    assert out[0].startswith("PASS") and " S0 " in out[0] and ACCT not in "\n".join(out)
    assert fc.fingerprint(ACCT) not in "\n".join(out)


def test_exit_code_3_when_only_not_checked_rows_remain():
    rep = fc.Report(rows=[fc.Row("S1", "GW-1", "PASS"), fc.Row("S8", "FK-5", "NOT_CHECKED")])
    assert rep.exit_code() == 3 and fc.RESULT_WORD[3] == "INCOMPLETE"


def test_pin_not_in_account_format_stops(world):
    assert _run(world, account="not-an-account")[0].exit_code() == 2


def test_map_account_failure_never_echoes_the_message(world, monkeypatch):
    import stock_agent.ibkr.account_map as am

    def boom(*a, **k):
        raise ValueError("NetLiquidation 12345.67 for U0000001")
    monkeypatch.setattr(am, "map_account", boom)
    rep, *_ = _run(world)
    row = next(r for r in rep.rows if r.refs == "FK-15" and "map_account" in r.detail)
    assert row.status == "FAIL" and "12345" not in row.detail and row.detail.endswith("ValueError")


# ------------------------------------------------------------------ opt-in S5R (lead ruling B)


class _Ev:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, h):
        self.handlers.append(h)
        return self

    def __isub__(self, h):
        self.handlers.remove(h)
        return self

    def emit(self, *a):
        for h in list(self.handlers):
            h(*a)


class _Resub(_Wrap):
    """Adds ib_async's `client.reqAccountUpdates` and `accountValueEvent` to the fake.
    mode: 'resend' (values + accountDownloadEnd), 'silent' (never ends), 'refuse' (client raises)."""

    def __init__(self, ib, mode="resend", **kw):
        super().__init__(ib, **kw)
        self.mode, self.sent, self.accountValueEvent = mode, [], _Ev()
        outer = self

        class Client:
            def reqAccountUpdates(self, subscribe, acct):
                if outer.mode == "refuse":
                    raise OSError("socket closed")
                outer.sent.append((subscribe, acct))

        self.client = Client()

    def __getattr__(self, name):
        if name == "reqAccountUpdatesAsync":
            def req(acct):
                self.sent.append((True, acct))
                fut = asyncio.get_event_loop().create_future()
                if self.mode == "resend":
                    for v in self._ib.accountValues(acct):
                        self.accountValueEvent.emit(v)
                    fut.set_result(None)
                return fut
            return req
        return super().__getattr__(name)


def test_resubscribe_is_unreachable_without_the_flag(world):
    holder = {}
    rep, *_ = _run(world, wrap=lambda ib: holder.setdefault("w", _Resub(ib)))
    assert holder["w"].sent == [] and not [r for r in rep.rows if r.step == "S5R"]
    plain, *_ = _run(world, wrap=lambda ib: _Wrap(ib))
    # flag off: same rows as without the client hook (measured durations aside)
    assert _without_timings(rep.lines()) == _without_timings(plain.lines())
    ro = fc.ReadOnlyIb(holder["w"])
    for bad in (lambda: ro.account_updates_unsubscribe(ACCT), lambda: ro.account_value_event, lambda: ro.client):
        with pytest.raises(fc.WriteRefused):
            bad()
    on = fc.ReadOnlyIb(holder["w"], unsubscribe_account=ACCT)
    with pytest.raises(fc.WriteRefused):
        on.account_updates_unsubscribe("U0000002")      # only the pinned account
    with pytest.raises(fc.WriteRefused):
        on.client                                        # nothing broader on ib.client
    assert holder["w"].sent == []


def test_resubscribe_resend_passes_and_leaves_the_subscription_on(world):
    holder = {}
    rep, *_ = _run(world, wrap=lambda ib: holder.setdefault("w", _Resub(ib)), probe_resubscribe=True)
    rows = [r for r in rep.rows if r.step == "S5R"]
    assert [r.status for r in rows] == ["NOTE", "PASS", "NOTE"], rep.lines()
    assert "accountDownloadEnd arrived True" in rows[1].detail and " 0 rows" not in rows[1].detail
    assert rows[-1].detail.endswith("left subscribed: True")
    assert holder["w"].sent == [(False, ACCT), (True, ACCT)]
    i = [r.step for r in rep.rows]
    assert i.index("S5R") > max(n for n, st in enumerate(i) if st == "S5") and i.index("S6") > i.index("S5R")
    assert ACCT not in "\n".join(rep.lines())


def test_resubscribe_silence_is_a_timeout_bounded_and_still_resubscribed(world):
    import time as _t

    holder = {}
    t0 = _t.monotonic()
    rep, *_ = _run(world, wrap=lambda ib: holder.setdefault("w", _Resub(ib, mode="silent")),
                   probe_resubscribe=True, resubscribe_timeout=0.3)
    assert _t.monotonic() - t0 < 20
    rows = [r for r in rep.rows if r.step == "S5R"]
    assert rows[1].status == "TIMEOUT" and "arrived False" in rows[1].detail
    assert rows[-1].detail.endswith("left subscribed: True") and holder["w"].sent[-1] == (True, ACCT)
    assert _status(rep, "S6") and _status(rep, "S14")      # the run went on
    assert rep.exit_code() == 1


def test_resubscribe_unsubscribe_failure_never_leaves_it_unsubscribed(world):
    rep, *_ = _run(world, wrap=lambda ib: _Resub(ib, mode="refuse"), probe_resubscribe=True)
    rows = [r for r in rep.rows if r.step == "S5R"]
    assert rows[0].status == "FAIL" and rows[0].detail.endswith("OSError")
    assert rows[-1].detail.endswith("left subscribed: True")


def test_main_passes_the_flag_only_when_given(world, monkeypatch):
    seen = []
    monkeypatch.setenv("IBKR_ACCOUNT", ACCT)

    async def fake(ib, s, **kw):
        seen.append(s.probe_resubscribe)
        return fc.Report(rows=[fc.Row("S1", "GW-1", "PASS")])
    monkeypatch.setattr(fc, "run_checks", fake)
    fc.main([], ib_factory=lambda: None)
    fc.main(["--probe-resubscribe"], ib_factory=lambda: None)
    assert seen == [False, True]


# ------------------------------------------------------------------ S3 clock diagnostics


class _Skew(_Wrap):
    """reqCurrentTimeAsync returns the gateway time shifted by the next offset (s), or hangs on None."""

    def __init__(self, ib, offsets, emit=None, **kw):
        super().__init__(ib, **kw)
        self.offsets, self.time_calls, self.emit = list(offsets), 0, emit

    def __getattr__(self, name):
        if name == "reqCurrentTimeAsync":
            async def now():
                off = self.offsets[min(self.time_calls, len(self.offsets) - 1)]
                self.time_calls += 1
                if self.emit:
                    self._ib.errorEvent.emit(-1, *self.emit, None)
                if off is None:
                    await asyncio.Event().wait()
                return self._ib.gateway.clock.now() + timedelta(seconds=off)
            return now
        return super().__getattr__(name)


def _s3(rep):
    return [r for r in rep.rows if r.step == "S3"]


def test_clock_takes_three_signed_samples_and_a_verdict(world):
    rep, *_ = _run(world, wrap=lambda ib: _Skew(ib, [0, 0, 0]))
    rows = _s3(rep)
    samples = [r for r in rows if r.detail.startswith("clock sample")]
    assert [r.status for r in samples] == ["NOTE"] * 3
    assert all("gateway minus host +0.0 s" in r.detail and "round trip" in r.detail and
               "whole-second resolution" in r.detail for r in samples)
    assert any(r.status == "NOTE" and "second clock reading: not available" in r.detail for r in rows)
    assert rows[-1].status == "PASS" and rows[-1].detail.startswith("gateway clock skew 0.0 s (worst of 3/3")
    assert rep.exit_code() == 0


def test_clock_positive_offset_is_signed_and_fails_between_thresholds(world):
    rep, *_ = _run(world, wrap=lambda ib: _Skew(ib, [10, 10, 10]))
    v = _s3(rep)[-1]
    assert v.status == "FAIL" and "gateway minus host +10.0 s" in v.detail and "skew 10.0 s" in v.detail
    assert _status(rep, "S15") and rep.exit_code() == 1        # FAIL does not stop the run


def test_clock_negative_offset_stops_and_still_reports_error_codes(world):
    rep, *_ = _run(world, wrap=lambda ib: _Skew(ib, [-1031, -1031, -1031]))
    v = _s3(rep)[-1]
    assert v.status == "STOP" and "gateway minus host -1031.0 s" in v.detail and "skew 1031.0 s" in v.detail
    assert not _status(rep, "S4") and not _status(rep, "S15")    # STOP still stops
    assert rep.rows[-1].step == "S14" and rep.exit_code() == 2


def test_clock_verdict_uses_the_worst_sample(world):
    rep, *_ = _run(world, wrap=lambda ib: _Skew(ib, [0, 40, 1]))
    v = _s3(rep)[-1]
    assert v.status == "STOP" and "gateway minus host +40.0 s" in v.detail and rep.exit_code() == 2


@pytest.mark.parametrize("offsets,landed", [([None], 0), ([+3, None, 0], 1), ([0, -2, None], 2)])
def test_a_missing_clock_sample_ends_sampling_and_the_run(world, offsets, landed):
    w = {}
    rep, *_ = _run(world, wrap=lambda ib: w.setdefault("x", _Skew(ib, offsets)))
    rows = _s3(rep)
    assert w["x"].time_calls == landed + 1             # no request after the missing reply
    samples = [r for r in rows if r.detail.startswith("clock sample")]
    assert [r.status for r in samples] == ["NOTE"] * landed + ["TIMEOUT"]
    for r, off in zip(samples, offsets[:landed]):
        assert f"gateway minus host {off:+.1f} s" in r.detail     # landed samples still reported, signed
    assert rows[-1].status == "NOTE" and rows[-1].detail.startswith(f"clock not established ({landed}/3 samples)")
    assert not any(r.status in ("PASS", "FAIL") for r in rows)
    assert not _status(rep, "S4") and rep.rows[-1].step == "S14" and rep.exit_code() == 1


def test_a_late_reply_cannot_be_credited_to_another_sample(world):
    """ib_async resolves the single "currentTime" future with whatever reply comes next; after
    a timeout no further reqCurrentTime is sent, so a late reply has nothing to land on."""
    w = {}
    rep, *_ = _run(world, wrap=lambda ib: w.setdefault("x", _Skew(ib, [None, 0, 0])))
    assert w["x"].time_calls == 1 and not any(r.status == "PASS" for r in _s3(rep))


def test_a_landed_sample_over_the_stop_threshold_stops_even_if_one_is_missing(world):
    rep, *_ = _run(world, wrap=lambda ib: _Skew(ib, [-1031, None]))
    v = _s3(rep)[-1]
    assert v.status == "STOP" and "gateway minus host -1031.0 s" in v.detail and "1/3 samples" in v.detail
    assert rep.exit_code() == 2


def test_a_failed_clock_sample_also_ends_the_run(world):
    class Boom(_Skew):
        def __getattr__(self, name):
            if name == "reqCurrentTimeAsync" and self.time_calls == 1:
                async def bad():
                    self.time_calls += 1
                    raise ConnectionError("reset")
                return bad
            return super().__getattr__(name)
    w = {}
    rep, *_ = _run(world, wrap=lambda ib: w.setdefault("x", Boom(ib, [0, 0, 0])))
    rows = _s3(rep)
    assert w["x"].time_calls == 2
    fail = [r for r in rows if r.status == "FAIL"]
    assert len(fail) == 1 and "ConnectionError" in fail[0].detail and "reset" not in fail[0].detail
    assert rows[-1].detail.startswith("clock not established (1/3 samples)") and rep.exit_code() == 1


def test_s14_is_emitted_on_stop_before_result_with_codes_only(world, monkeypatch, capsys):
    clock, gw = world
    monkeypatch.setenv("IBKR_ACCOUNT", ACCT)

    def factory():
        return _Skew(FakeIbkr(gw), [-1031], emit=(2105, f"HMDS farm broken for {ACCT}"))  # text must not print
    code = fc.main(["--tick-wait", "0", "--step-timeout", "0.3", "--deadline", "30"], ib_factory=factory)
    out = capsys.readouterr().out.splitlines()
    assert code == 2 and out[-1] == "RESULT STOP (exit 2)"
    assert out[-2].split()[:2] == ["PASS", "S14"] and "2105" in out[-2]
    assert ACCT not in "\n".join(out) and "HMDS" not in "\n".join(out)
    assert sum("clock sample" in line for line in out) == 3 and out[-3].startswith("STOP")


def test_s14_is_emitted_when_the_deadline_ends_the_run(world):
    rep, *_ = _run(world, wrap=lambda ib: _Wrap(ib, hang={"accountSummaryAsync"}), deadline_s=0.6,
                   step_timeout=5)
    assert any(r.status == "TIMEOUT" and "deadline" in r.detail for r in rep.rows)
    assert [r.step for r in rep.rows].count("S14") == 1 and rep.exit_code() == 1
