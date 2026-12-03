"""One entry permit per verified refresh (lead ruling, 3 Dec 2026; entry_permit.py).

Every non-risk-reducing write needs the permit of the last verified account refresh: same
connection generation, same stream readiness incarnation (captured BEFORE the summary was
sent), the pinned regime, unexpired, and the order's all-in cost within the permit's funds.
Fills keep their reservation until positively covered. Synthetic ids, round numbers.
"""

from __future__ import annotations

import dataclasses
from datetime import date, timedelta
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.entry_permit import ExecBook, stock_fee_reserve
from tests.ibkr_mini_fake import AccountValue, CommissionReport, Position, proven_rows
from tests.test_ibkr_equity import LIVE, _gateway_marker, make, req, run, stock  # noqa: F401 - fixture

D = Decimal
DAY = date(2026, 11, 24)


def _sell():
    return req(side="sell", qty=1, position_intent="sell_to_close", client_order_id="sa-exit-1")


async def _connected(prep=None, *, regime="cash", **kw):
    ib, c = make(**kw)
    c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime=regime)
    if prep is not None:
        prep(ib)
    ib.positions = [Position(LIVE, stock(), 2, 40.0)]
    assert await c.connect()

    async def held(symbol):
        return 2.0                                   # the bot's journal: 2 own shares
    c.own_held_qty = held
    return ib, c


# ------------------------------------------------------------------ risk's reproduced cases


def test_summary_without_settled_cash_issues_no_permit_and_a_direct_buy_is_refused():
    """Risk (a): the summary omits SettledCash, the stream holds a recent pinned event and
    every other proof input passes; the old code set account_proven and accepted a direct
    submit_order BUY. Now no permit: the BUY is refused, the exit goes."""
    async def go():
        ib, c = await _connected()
        ib.summary_values = [r for r in proven_rows(LIVE) if r.tag != "SettledCash"]
        ib.push("NetLiquidation", "10000", "USD")      # a recent unrelated pinned stream row
        await c.get_account()
        assert c.session.permit is None
        n = len(ib.placed)
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        assert len(ib.placed) == n
        await c.submit_order(_sell())                  # exits still go
        assert len(ib.placed) == n + 1
        await c.aclose()
    run(go())


def test_account_ready_flap_after_the_summary_end_issues_no_permit():
    """Risk (b): AccountReady false -> true lands right after the summary End, before the
    clock and map steps. The token captured before the summary send no longer matches, so
    this refresh issues nothing; the next refresh (started after recovery) does."""
    async def go():
        ib, c = await _connected()

        def flap(kind, rid):
            if kind == "summary":
                ib.push("AccountReady", "false")
                ib.push("AccountReady", "true")
        ib.after_end = flap
        await c.get_account()
        assert c.session.permit is None
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        ib.after_end = None
        await c.get_account()                          # started after the recovery
        assert c.session.permit is not None
        await c.submit_order(req())
        await c.aclose()
    run(go())


@pytest.mark.parametrize("pin", ["", "regt"])
def test_missing_or_mismatched_regime_pin_means_no_entries(pin):
    async def go():
        ib, c = await _connected(regime=pin)
        await c.get_account()
        assert c.session.permit is None
        assert "pinned" in c.session.entry_blocks["account_proof"] or "IBKR_EXPECTED_REGIME" in \
            c.session.entry_blocks["account_proof"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        await c.submit_order(_sell())
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ spending the permit


def test_permit_is_spent_at_send_time_and_refuses_what_it_cannot_cover():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c.session.permit.funds == D(10000)
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))   # ~5000 + fees
        with pytest.raises(BrokerError, match="permits"):
            await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-b"))
        await c.submit_order(req(qty=10, limit_price=50.0, client_order_id="sa-c"))     # fits the rest
        await c.aclose()
    run(go())


def test_open_buys_and_unbounded_buys_reduce_or_void_the_next_permit():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
        await c.get_account()                          # the resting buy is reserved, fees too
        assert c.session.permit.funds == D(10000) - D(5000) - stock_fee_reserve(D(100), D(50), D(1))
        ib._trades[-1].order.lmtPrice = 0              # a manual buy with no executable bound
        await c.get_account()
        assert c.session.permit is None
        await c.aclose()
    run(go())


def test_market_buy_has_no_bounded_cost_and_is_refused():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        with pytest.raises(BrokerError, match="bounded"):
            await c.submit_order(req(type="market", limit_price=None))
        await c.aclose()
    run(go())


def test_a_fill_stays_reserved_until_a_later_summary_shows_it():
    """No 5 s expiry: the summary sent after the fill but still showing the old cash keeps
    the hold; one showing the debit releases it."""
    async def go():
        ib, c = await _connected()
        await c.get_account()                          # baseline: cash 10000, nothing open
        o = await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
        f = ib.fill(ib._trades[-1], 100, 50.0, "0000e.01")
        c._on_commission(None, f, CommissionReport("0000e.01", 1.0, "USD"))
        assert o.client_order_id == "sa-a"
        await c.get_account()                          # summary unchanged: not yet reflected
        assert c.session.permit.funds == D(10000) - D(5001)
        rows = proven_rows(LIVE, nlv="10000", cash="4999")      # the debit is reflected
        ib.values = [r for r in rows if r.tag != "Cushion"] + [AccountValue(LIVE, "Cushion", "0.4999", "")]
        await c.get_account()
        assert not c.holds.execs                       # covered by the reflected debit
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ ExecBook


def _book():
    return ExecBook(fee_minimum=D(1))


def test_execution_hold_kept_until_a_summary_sent_after_it_shows_the_debit():
    b = _book()
    b.cover(cash=D(10000), sent=1.0, day=DAY, executions_read_started=1.5)        # baseline
    b.record("0000a.01", "BOT", 10, 100, received=2.0, day=DAY)
    assert b.held() == D(1000) + stock_fee_reserve(D(10), D(100), D(1))           # fee unknown: reserve
    b.commission("0000a.01", "1.09", received=2.5)
    assert b.held() == D("1001.09")
    b.cover(cash=D(10000), sent=3.0, day=DAY, executions_read_started=3.5)        # not reflected
    assert b.held() == D("1001.09")
    b.cover(cash=D("8998.91"), sent=2.2, day=DAY, executions_read_started=2.3)    # sent before the report
    assert b.held() == D("1001.09")
    b.cover(cash=D("8998.91"), sent=4.0, day=DAY, executions_read_started=4.5)
    assert b.held() == 0


def test_a_deposit_hides_the_debit_so_the_hold_stays_until_the_next_day():
    b = _book()
    b.cover(cash=D(10000), sent=1.0, day=DAY, executions_read_started=1.5)
    b.record("0000a.01", "BOT", 10, 100, received=2.0, day=DAY)
    b.commission("0000a.01", "1", received=2.0)
    b.cover(cash=D(10000) - D(1001) + D(2000), sent=3.0, day=DAY, executions_read_started=3.5)
    assert b.held() == D(1001)
    b.cover(cash=D(11000), sent=5.0, day=DAY + timedelta(days=1), executions_read_started=5.5)
    assert b.held() == 0
    b.record("0000a.01", "BOT", 10, 100, received=6.0, day=DAY)                     # a resync re-read
    assert b.held() == 0


def test_a_correction_replaces_the_earlier_revision():
    b = _book()
    b.record("0000a.01", "BOT", 10, 100, received=2.0, day=DAY)
    b.record("0000a.02", "BOT", 5, 100, received=3.0, day=DAY)                       # corrected to 5
    assert len(b.execs) == 1
    assert b.held() == D(500) + stock_fee_reserve(D(5), D(100), D(1))


def test_a_cancel_remainder_is_held_until_a_later_executions_read():
    """A last fill can race the cancel: the remainder stays reserved until a refresh whose
    executions read started after the cancel was received."""
    b = _book()
    b.hold_cancel("7:70", D(500), received=2.0)
    b.cover(cash=D(10000), sent=1.0, day=DAY, executions_read_started=1.9)
    assert b.held() == D(500)
    b.cover(cash=D(10000), sent=3.0, day=DAY, executions_read_started=3.1)
    assert b.held() == 0


def test_sells_never_fund_only_their_fees_are_held():
    b = _book()
    b.record("0000s.01", "SLD", 10, 100, received=2.0, day=DAY)
    b.commission("0000s.01", "1", received=2.0)
    assert b.held() == D(1)


def test_an_unknown_previous_baseline_never_covers():
    b = _book()
    b.record("0000a.01", "BOT", 10, 100, received=2.0, day=DAY)                     # before any baseline
    b.commission("0000a.01", "1", received=2.0)
    b.cover(cash=D(0), sent=3.0, day=DAY, executions_read_started=3.5)
    assert b.held() == D(1001)
