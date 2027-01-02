"""One entry permit per verified refresh (lead rulings F1-F4, 3 Dec 2026; entry_permit.py).

Every non-risk-reducing write needs the permit of the last verified account refresh: same
connection generation, same stream readiness incarnation (captured BEFORE the summary was
sent), the pinned regime, unexpired, and the order's all-in cost within the permit's funds
(F1: min of the gross, broker and trade-date cash caps, 2% NetLiq floor). Any capital
event voids it (F3); fills keep their hold until positions and cash both reflect them.
Synthetic ids, round numbers.
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.entry_permit import ExecBook, stock_fee_reserve
from stock_agent.ibkr.ib_types import Contract, Order
from tests.ibkr_ibsg_fake import ibsg_summary_rows, make_ibsg
from tests.ibkr_mini_fake import AccountValue, CommissionReport, Position, Trade, proven_rows
from tests.test_ibkr_equity import (  # noqa: F401 - fixture
    _MARKER, LIVE, PAPER, _gateway_marker, a_minute_later, make, own_lot, paper_marker, req, run, stock)

D = Decimal


def _sell():
    return req(side="sell", qty=1, position_intent="sell_to_close", client_order_id="sa-exit-1")


async def _connected(prep=None, *, regime=None, paper=False, **kw):
    """``paper=True``: the paper tuple (DU, 4002, the paper marker; the caller patched it with
    paper_marker). Security 218be1e2: a Reg T regime runs only in paper mode."""
    if paper:
        kw = dict(kw, accounts=(PAPER,), pin=PAPER, allow=False)
    if regime is None:   # lead 29 Dec 2026: live runs margin_no_borrow; paper keeps cash
        regime = "cash" if paper else "margin_no_borrow"
    ib, c = make(**kw)
    c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime=regime,
                                                          port=4002 if paper else c.settings.port)
    if prep is not None:
        prep(ib)
    own_lot(c, ib, 2, account=PAPER if paper else LIVE)     # 2 SPYX the bot bought (exits are real)
    assert await c.connect()

    async def held(symbol, con=None):
        return 2.0                                   # the bot's journal: 2 own shares
    c.own_held_qty = held
    return ib, c


# ------------------------------------------------------------------ risk's reproduced cases


def test_stream_amounts_never_fund_a_permit():
    """Risk (a), under F1: the summary omits SettledCash and the stream holds a large
    SettledCash and NetLiquidation; only this refresh's summary amounts fund the permit."""
    async def go():
        ib, c = await _connected()
        ib.summary_values = [r for r in proven_rows(LIVE) if r.tag != "SettledCash"]
        ib.push("SettledCash", "50000", "USD")
        ib.push("NetLiquidation", "50000", "USD")
        await c.get_account()
        assert c.session.permit.funds == D(9800)
        with pytest.raises(BrokerError, match="permits"):
            await c.submit_order(req(qty=200, limit_price=50.0))
        await c.submit_order(_sell())                  # exits still go
        await c.aclose()
    run(go())


def test_account_ready_flap_after_the_summary_end_issues_no_permit():
    """Risk (b): AccountReady false -> true lands right after the summary End, before the
    clock and map steps. The token captured before the summary send no longer matches, so
    this refresh issues nothing; F4: neither does any later one on this connection.""" 
    async def go():
        ib, c = await _connected()
        closes, real_disconnect = [], ib.disconnect

        def disconnect():
            closes.append(ib.connected)
            real_disconnect()
        ib.disconnect = disconnect

        def flap(kind, rid):
            if kind == "summary":
                ib.push("AccountReady", "false")
                ib.push("AccountReady", "true")
        ib.after_end = flap
        await c.get_account()
        assert c.session.permit is None
        with pytest.raises(BrokerError, match="paused|socket closed"):
            await c.submit_order(req())
        ib.after_end = None
        await asyncio.sleep(0)                         # R5: the flap closes this socket
        # (it lands during the account read's spaced clock check now, so the supervisor
        # may already have reconnected: the close itself is what is pinned)
        assert closes[:1] == [True] and c.session.permit is None
        a_minute_later(ib, c)
        assert await c.connect()
        ib.heartbeat(ib.now.strftime("%H:%M"))         # R13: a cached connect beat waits for this tick
        await c.get_account()
        assert c.session.permit is not None
        await c.submit_order(req())
        await c.aclose()
    run(go())


@pytest.mark.parametrize("pin", ["", "regt", "cash"])
def test_missing_or_mismatched_regime_pin_means_no_entries(pin):
    """Lead 29 Dec 2026 (was Security 218be1e2 s.1, cash-only): live runs only margin_no_borrow;
    a blank, Reg T or cash pin in live mode is a broken session tuple, so every write (entries
    AND exits) is refused."""
    async def go():
        ib, c = await _connected(regime=pin)
        await c.get_account()
        assert c.session.permit is None
        with pytest.raises(BrokerError, match="live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"):
            await c.submit_order(req())
        with pytest.raises(BrokerError, match="live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"):
            await c.submit_order(_sell())
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_a_paper_regime_pin_mismatch_means_no_entries_but_exits_go(monkeypatch):
    """The account-proof pin check itself (paper tuple, valid pin regt, broker CASH)."""
    paper_marker(monkeypatch)

    async def go():
        ib, c = await _connected(regime="regt", paper=True)
        await c.get_account()
        assert c.session.permit is None
        assert "pinned" in c.session.entry_blocks["account_proof"] or "IBKR_EXPECTED_REGIME" in \
            c.session.entry_blocks["account_proof"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        await c.submit_order(_sell())
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ F1 funding


def _rows(**usd):
    """proven_rows with some USD amounts replaced (round numbers)."""
    rows = [r for r in proven_rows(LIVE) if not (r.tag in usd and r.currency == "USD")]
    return rows + [AccountValue(LIVE, t, v, "USD") for t, v in usd.items()]


def test_ibsg_account_without_settled_cash_gets_a_permit_and_a_buy_goes():
    """C4.1 S5: the IBSG summary has no SettledCash. F1 funds the permit from the summary:
    min(0.98 x 10000 - 0, 10000 - 2%, 10000 - 2%) = 9800, and a buy is sent."""
    async def go():
        ib, c = make_ibsg(marker=_MARKER["path"])
        assert await c.connect()
        await c.get_account()
        assert c.session.permit is not None and c.session.permit.funds == D(9800)
        await c.submit_order(req(qty=10, limit_price=50.0, client_order_id="sa-ibsg-1"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("usd, borrowing, funds", [
    ({}, False, D(9800)),                                                    # 2% floor
    ({"GrossPositionValue": "4000", "TotalCashValue": "6000"}, False, D(5800)),   # (a) and (c)
    ({"AvailableFunds": "3000"}, False, D(2800)),                            # (b) AvailableFunds
    ({"LookAheadAvailableFunds": "2000"}, False, D(1800)),                   # (b) look-ahead
    ({"SettledCash": "1000"}, False, D(800)),                                # delivered: extra min
    ({"AvailableFunds": "66000", "LookAheadAvailableFunds": "66000", "TotalCashValue": "10000"}, False, D(9800)),
    ({"AvailableFunds": "66000", "LookAheadAvailableFunds": "66000", "SettledCash": "66000",
      "ExcessLiquidity": "66000", "LookAheadExcessLiquidity": "66000"}, True, D(20000)),  # (a) 2 x NLV
])
def test_f1_spend_limit_is_the_minimum_of_the_caps(usd, borrowing, funds, monkeypatch):
    """Lead 29 Dec 2026: borrowing (MARGIN_ENABLED true) is refused in live, so the borrowing
    row runs in paper scope (Reg T); the others run on the live margin_no_borrow tuple."""
    async def go():
        if borrowing:
            ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows("3")), regime="regt",
                                     paper=paper_marker(monkeypatch) is not None)
            c.config = SimpleNamespace(MARGIN_ENABLED=True, MAX_GROSS_EXPOSURE_PCT=2.0, MIN_FREE_CASH_PCT=0.02,
                                       MARGIN_MIN_EXCESS_PCT=0.25)
            ib.summary_values = _regt_rows("3", **usd)
        else:
            ib, c = await _connected()
            ib.summary_values = _rows(**usd)
        await c.get_account()
        assert c.session.permit is not None and c.session.permit.funds == funds
        await c.aclose()
    run(go())


def test_the_2pct_floor_is_kept_at_the_final_send():
    """Risk BLOCK 5f88479 (2): 196 x 50 left 92 USD. The floor is part of the permit, so
    the adapter refuses it even when the strategy preflight is bypassed."""
    async def go():
        ib, c = await _connected()
        await c.get_account()
        with pytest.raises(BrokerError, match="permits"):
            await c.submit_order(req(qty=196, limit_price=50.0, client_order_id="sa-floor"))
        assert not ib.placed
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ spending the permit


def test_permit_is_spent_at_send_time_and_refuses_what_it_cannot_cover():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c.session.permit.funds == D(9800)
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))   # ~5000 + fees
        assert c.session.permit is None                # F3: one entry per permit
        with pytest.raises(BrokerError, match="permits"):   # renewed: sa-a is a commitment
            await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-b"))
        await c.submit_order(req(qty=10, limit_price=50.0, client_order_id="sa-c"))     # fits the rest
        assert [o.orderRef for _, o in ib.placed] == ["sa-a", "sa-c"]
        await c.aclose()
    run(go())


def test_an_order_sent_but_not_yet_seen_stays_charged_into_the_next_permit():
    """Resubmit-on-reconnect gate: an own buy IBKR has not shown yet stays charged until
    a refresh's open-order read shows it (then it is an open-order commitment)."""
    async def go():
        ib, c = await _connected()
        await c.get_account()
        hidden = []
        real_open = ib.reqAllOpenOrdersAsync

        async def unseen():
            return [t for t in await real_open() if t.order.orderRef not in hidden]
        ib.reqAllOpenOrdersAsync = unseen
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
        hidden.append("sa-a")
        await c.get_account()
        cost = D(5000) + stock_fee_reserve(D(100), D(50), D(1))
        assert c.session.permit.funds == D(9800)
        assert c.session.permit_spent == cost          # carried, not reset
        hidden.clear()
        await c.get_account()
        assert c.session.permit.funds == D(9800) - cost and c.session.permit_spent == 0
        await c.aclose()
    run(go())


def test_open_buys_and_unbounded_buys_reduce_or_void_the_next_permit():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
        await c.get_account()                          # the resting buy is reserved, fees too
        assert c.session.permit.funds == D(9800) - D(5000) - stock_fee_reserve(D(100), D(50), D(1))
        ib.wire_order(ib._trades[-1]).lmtPrice = 0     # the broker's copy: a manual buy with no executable bound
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


def test_renewal_is_bounded_and_logs_each_reason_once(caplog):
    async def go():
        ib, c = await _connected()
        ib.summary_values = _rows(TotalCashValue="100")          # never enough
        n = ib.summary_ids
        for i in range(3):
            with pytest.raises(BrokerError, match="paused"):
                await c.submit_order(req(client_order_id=f"sa-r{i}"))
        assert len(n) <= 6                              # at most 2 refreshes per entry
        await c.aclose()
    run(go())
    assert sum("permit not issued" in r.message for r in caplog.records) == 1


# ------------------------------------------------------------------ F3 capital events


def _foreign_buy(ib, qty=100, lmt=60.0):
    o = Order(action="BUY", totalQuantity=qty, lmtPrice=lmt, orderType="LMT", orderId=77, clientId=0,
              permId=990077, orderRef="", account=LIVE)
    t = Trade(stock(), o, __import__("tests.ibkr_mini_fake", fromlist=["OrderStatus"]).OrderStatus(
        77, "Submitted", 0, qty, permId=990077, clientId=0))
    ib._trades.append(t)
    return t


def test_a_foreign_buy_and_a_foreign_fill_after_issue_void_the_permit():
    """Risk BLOCK 5f88479 (3): a manual buy appears and 6000 executes after the permit was
    issued; the permit must not stay at its old funds."""
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c.session.permit is not None
        t = _foreign_buy(ib)
        c._on_order(t)
        assert c.session.permit is None                # voided synchronously
        c.skip += 6
        await c.get_account()                          # R3: foreign activity latches entries
        assert c.session.permit is None and "foreign activity" in c.session.entry_blocks["account_proof"]
        assert c.clear_foreign_activity(by="operator") == 1
        await c.get_account()                          # counted as a commitment now
        assert c.session.permit.funds == D(9800) - D(6000) - stock_fee_reserve(D(100), D(60), D(1))
        ib.fill(t, 100, 60.0, "0000f.01")
        c._journal(t.fills[-1])
        assert c.session.permit is None
        c.clear_foreign_activity(by="operator")
        await c.get_account()                          # under 5 s since the execution
        assert "settling" in c.session.entry_blocks["account_proof"]
        c.skip += 6
        await c.get_account()                          # not reflected: the hold stays
        assert c.session.permit.funds == D(9800) - D(6000) - stock_fee_reserve(D(100), D(60), D(1))
        await c.aclose()
    run(go())


def test_unchanged_order_re_reads_are_not_capital_events():
    async def go():
        ib, c = await _connected()
        t = _foreign_buy(ib)
        c._on_order(t)
        c.skip += 6
        await c.get_account()                          # R3 latch, then the operator clears it
        c.clear_foreign_activity(by="operator")
        await c.get_account()
        assert c.session.permit is not None
        c._on_order(t)                                 # the same state again
        assert c.session.permit is not None
        t.order.lmtPrice = 61.0                        # a modify
        c._on_order(t)
        assert c.session.permit is None
        await c.aclose()
    run(go())


def test_a_capital_event_during_the_refresh_voids_its_issuance():
    async def go():
        ib, c = await _connected()
        t = _foreign_buy(ib)
        ib.after_end = lambda kind, rid: kind == "summary" and c._on_order(t)
        await c.get_account()
        assert c.session.permit is None
        assert "capital event" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_a_fill_stays_held_until_positions_and_cash_both_reflect_it():
    async def go():
        ib, c = await _connected()
        await c.get_account()                          # baseline: cash 10000, 2 shares
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
        f = ib.fill(ib._trades[-1], 100, 50.0, "0000e.01")
        c._journal(f)
        c._on_commission(None, f, CommissionReport("0000e.01", 1.0, "USD"))
        c.skip += 6
        await c.get_account()                          # summary unchanged: not yet reflected
        assert c.session.permit.funds == D(9800) - D(5001)
        ib.summary_values = _rows(TotalCashValue="4999", GrossPositionValue="5000", SettledCash="4999")
        await c.get_account()                          # cash moved, positions did not
        assert c.holds.execs and c.session.permit is None      # counted twice until proven: no funds
        assert "no funds" in c.session.entry_blocks["account_proof"]
        ib.positions = [Position(LIVE, stock(), 102, 5080.0 / 102)]   # IBKR: one row per conId (3179d2b)
        await c.get_account()                          # summary and positions reflect it, the Multi not
        assert c.holds.execs                           # Risk S1: live needs the Multi to show it too
        ib.multi_values = [AccountValue(LIVE, "$LEDGER-CashBalance", "4999.0000", "USD"),
                           AccountValue(LIVE, "SettledCashByDate", "20261124:4999.0000000", "USD"),
                           AccountValue(LIVE, "SettledCashByDate-S", "20261124:4999.0000000", "USD")]
        await c.get_account()                          # all reflect it
        assert not c.holds.execs
        assert c.session.permit.funds == D(4999) - D(200)
        await c.aclose()
    run(go())


def test_r1_stale_gross_position_value_keeps_the_fill_held_and_refuses_the_second_buy(monkeypatch):
    """Risk BLOCK a6b9647: REG T, 1.10 x 10000, no SettledCash. A 5000 buy fills; positions
    and TCV move but the same summary's GPV is still 0. The hold stays, so a 7000 buy is
    refused (it would make >= 12000 gross against an 11000 cap). Lead 29 Dec 2026: borrowing
    (MARGIN_ENABLED true) is refused in live, so this runs in paper scope (Reg T)."""
    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows("3")), regime="regt",
                                 paper=paper_marker(monkeypatch) is not None)
        c.config = SimpleNamespace(MARGIN_ENABLED=True, MAX_GROSS_EXPOSURE_PCT=1.10, MIN_FREE_CASH_PCT=0.02,
                                   MARGIN_MIN_EXCESS_PCT=0.25)
        big = {"AvailableFunds": "66000", "LookAheadAvailableFunds": "66000", "ExcessLiquidity": "66000",
               "LookAheadExcessLiquidity": "66000"}

        def ibsg(**usd):                                         # IBSG: no SettledCash at all
            return [r for r in _regt_rows("3", **(big | usd)) if r.tag != "SettledCash"]
        ib.summary_values = ibsg()
        await c.get_account()
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-r1-a"))
        f = ib.fill(ib._trades[-1], 100, 50.0, "0000e.01")
        c._journal(f)
        c._on_commission(None, f, CommissionReport("0000e.01", 1.0, "USD"))
        c.skip += 6
        ib.positions = [Position(PAPER, stock(), 102, 5080.0 / 102)]   # IBKR: one row per conId (3179d2b)
        ib.summary_values = ibsg(TotalCashValue="4999", GrossPositionValue="0")
        await c.get_account()
        assert c.holds.held() == D(5001)                         # GPV did not move: not reflected
        assert c.session.permit.funds == D(11000) - D(5001)
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=140, limit_price=50.0, client_order_id="sa-r1-b"))
        assert len(ib.placed) == 1
        ib.summary_values = ibsg(TotalCashValue="4999", GrossPositionValue="5000")
        await c.get_account()
        assert c.holds.held() == 0 and c.session.permit.funds == D(11000) - D(5000)
        await c.aclose()
    run(go())


def test_an_unrelated_cash_drop_does_not_release_the_hold():
    """Risk BLOCK 5f88479 (1): cash fell, but by more than the fill (or a deposit masked
    it); one aggregate movement is never taken as the fill."""
    async def go():
        ib, c = await _connected()
        await c.get_account()
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
        f = ib.fill(ib._trades[-1], 100, 50.0, "0000e.01")
        c._journal(f)
        c._on_commission(None, f, CommissionReport("0000e.01", 1.0, "USD"))
        c.skip += 6
        ib.positions = [Position(LIVE, stock(), 102, 5080.0 / 102)]   # IBKR: one row per conId (3179d2b)
        for cash in ("3999", "6999"):                  # an extra 1000 drop; a 2000 deposit
            ib.summary_values = _rows(TotalCashValue=cash)
            await c.get_account()
            assert c.holds.execs
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ F2 currency


@pytest.mark.parametrize("prep, state", [
    (lambda ib: ib.push("$LEDGER-CashBalance", "100", "EUR"), "some"),
    (lambda ib: ib.push("SettledCashByDate", "20261201 100", "SGD"), "some"),
    (lambda ib: setattr(ib, "stream_values", [r for r in proven_rows(LIVE) if not r.tag.startswith("$LEDGER-")]
                        + [AccountValue(LIVE, "CashBalance", "10000", "USD")]), "unknown"),     # bare names only
    (lambda ib: setattr(ib, "stream_values", [r for r in proven_rows(LIVE) if r.currency != "BASE"]), "unknown"),
    (lambda ib: setattr(ib, "stream_values", [r for r in proven_rows(LIVE) if r.tag != "$LEDGER-TotalCashBalance"
                                              or r.currency != "USD"]), "unknown"),
    (lambda ib: setattr(ib, "stream_values", [r for r in proven_rows(LIVE) if r.tag != "SettledCashByDate"]),
     "unknown"),                                                              # R6: no bare schedule
    (lambda ib: setattr(ib, "stream_values", [r for r in proven_rows(LIVE) if r.tag != "SettledCashByDate"
                                              or r.currency != "BASE"]), "unknown"),   # R6: USD only
])
def test_foreign_currency_state_must_be_proven_none(prep, state):
    async def go():
        ib, c = make()
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow")
        if state == "unknown":
            prep(ib)
        assert await c.connect()
        if state == "some":
            prep(ib)                                   # a later row: veto until reconnect
        account = await c.get_account()
        assert c.stream.currency_state() == state
        assert account.margin_capacity.currency_state == state
        assert f"foreign-currency state {state}" in c.session.entry_blocks["account_proof"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        if state == "some":
            ib.disconnect()
            a_minute_later(ib, c)                      # R13: the reconnect's beat is a newer minute
            assert await c.connect()                   # a clean batch on a new connection
            await c.get_account()
            assert c.session.permit is not None
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ ExecBook


def _book():
    return ExecBook(fee_minimum=D(1))


def _covered(b, cash, shares=10, sent=4.0, gpv=None, settled=None):
    """One verified refresh; GrossPositionValue defaults to the position at $100."""
    gpv = D(shares) * 100 if gpv is None else D(gpv)
    b.cover(cash=D(cash), positions={5: D(shares)}, sent=sent, gpv=gpv,
            settled=None if settled is None else D(settled))


def test_execution_hold_kept_until_cash_and_positions_reflect_it():
    b = _book()
    _covered(b, 10000, 0, sent=1.0)                                                # baseline
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    assert b.held() == D(1000) + stock_fee_reserve(D(10), D(100), D(1))           # fee unknown: reserve
    b.commission("0000a.01", "1.09", received=2.5)
    assert b.held() == D("1001.09")
    _covered(b, 10000, 10, sent=3.0)                                               # cash not reflected
    _covered(b, "8998.91", 0, sent=3.5)                                            # positions not reflected
    _covered(b, "8998.91", 10, sent=2.2)                                           # sent before the report
    assert b.held() == D("1001.09")
    _covered(b, "8998.91", 10, sent=4.0)
    assert b.held() == 0


def test_a_deposit_or_unrelated_drop_keeps_the_hold_with_no_calendar_release():
    b = _book()
    _covered(b, 10000, 0, sent=1.0)
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    b.commission("0000a.01", "1", received=2.0)
    _covered(b, 10000 - 1001 + 2000, sent=3.0)                                     # a deposit
    _covered(b, 10000 - 1001 - 500, sent=4.0)                                      # an unrelated drop
    _covered(b, 10000 - 1001 + 2000, sent=1e9)                                     # days later
    assert b.held() == D(1001)


def test_a_re_read_or_an_older_revision_changes_nothing():
    b = _book()
    assert b.record("0000a.02", "BOT", 5, 100, received=2.0, con=5)
    assert not b.record("0000a.02", "BOT", 5, 100, received=3.0, con=5)           # a re-read
    assert not b.record("0000a.01", "BOT", 10, 100, received=3.0, con=5)          # arrives late
    assert b.held() == D(500) + stock_fee_reserve(D(5), D(100), D(1))


def test_an_upward_correction_or_larger_fee_after_coverage_reopens_the_increase():
    """Risk repro: covered rev .01 for 1001, then .02 for 2002 was still held at 0."""
    b = _book()
    _covered(b, 10000, 0, sent=1.0)
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    b.commission("0000a.01", "1", received=2.0)
    _covered(b, 8999, 10, sent=3.0)
    assert b.held() == 0
    assert b.record("0000a.02", "BOT", 20, 100, received=4.0, con=5)
    assert b.held() >= D(1000)                                                     # the increase
    b2 = _book()
    _covered(b2, 10000, 0, sent=1.0)
    b2.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    b2.commission("0000a.01", "1", received=2.0)
    _covered(b2, 8999, 10, sent=3.0)
    b2.commission("0000a.01", "4", received=4.0)                                  # a larger fee later
    assert b2.held() == D(3)


def test_a_cancel_remainder_is_held_until_executions_account_for_every_fill():
    b = _book()
    b.hold_cancel("p7", D(500), filled=5)
    _covered(b, 10000, sent=1.0)
    assert b.held() == D(500)
    b.record("0000c.01", "BOT", 5, 100, received=2.0, order="p7", con=5)
    _covered(b, 10000, sent=3.0)
    assert D(500) not in [a for a, _ in b.cancel_holds.values()]


def test_sells_never_fund_only_their_fees_are_held():
    b = _book()
    b.record("0000s.01", "SLD", 10, 100, received=2.0, con=5)
    b.commission("0000s.01", "1", received=2.0)
    assert b.held() == D(1)


def test_an_unknown_previous_baseline_never_covers():
    b = _book()
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)                     # before any baseline
    b.commission("0000a.01", "1", received=2.0)
    _covered(b, 0, sent=3.0)
    assert b.held() == D(1001)


def test_r1_fill_needs_gross_position_value_to_rise_in_the_same_summary():
    """Risk's counterexample: positions +100 and TCV down, but the summary's GPV is still 0
    (stale): the hold stays, so a second buy cannot spend the same money."""
    b = _book()
    _covered(b, 10000, 0, sent=1.0, gpv=0)
    b.record("0000a.01", "BOT", 100, 50, received=2.0, con=5)
    b.commission("0000a.01", "1", received=2.0)
    _covered(b, 4999, 100, sent=8.0, gpv=0)                                       # GPV not moved
    assert b.held() == D(5001)
    _covered(b, 4999, 100, sent=9.0, gpv=5000 - 102)                              # outside $1 + 2% x 5000
    assert b.held() == D(5001)
    _covered(b, 4999, 100, sent=10.0, gpv=5000 - 101)                             # the band edge
    assert b.held() == 0


def test_r1_gpv_band_allows_drift_on_the_baseline_book():
    b = _book()
    _covered(b, 10000, 0, sent=1.0, gpv=20000)                                    # band: 1 + 20 + 100
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    b.commission("0000a.01", "1", received=2.0)
    _covered(b, 8999, 10, sent=8.0, gpv=21000 + 122)
    assert b.held() == D(1001)
    _covered(b, 8999, 10, sent=9.0, gpv=21000 - 121)
    assert b.held() == 0


def test_r1_delivered_settled_cash_must_reflect_too():
    b = _book()
    _covered(b, 10000, 0, sent=1.0, settled=10000)
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    b.commission("0000a.01", "1", received=2.0)
    _covered(b, 8999, 10, sent=8.0, settled=10000)                               # settled not moved
    _covered(b, 8999, 10, sent=8.5)                                              # settled no longer sent
    assert b.held() == D(1001)
    _covered(b, 8999, 10, sent=9.0, settled=8999)
    assert b.held() == 0


# ------------------------------------------------------------- R4: final-send day-trade gates

def _regt_rows(dtr="-1", **usd):
    """A Reg T PAPER account (Security 218be1e2: Reg T runs only in paper mode)."""
    rows = [r for r in proven_rows(PAPER) if not (r.tag in usd and r.currency == "USD")]
    rows += [AccountValue(PAPER, t, v, "USD") for t, v in usd.items()]
    rows = [r for r in rows if r.tag not in ("TradingType-S", "DayTradesRemaining")]
    return rows + [AccountValue(PAPER, "TradingType-S", "REGT", ""), AccountValue(PAPER, "DayTradesRemaining", dtr, "")]


@pytest.mark.parametrize("dtr, sent", [("1", False), ("0", False), ("3", True)])
def test_r4_delivered_day_trades_remaining_binds_at_the_final_send(dtr, sent, monkeypatch):
    """Under 25,000 on Reg T, DayTradesRemaining 0 or 1 keeps the last round trip for an
    exit: the adapter refuses the opening buy itself (not only the risk manager)."""
    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows(dtr)), regime="regt", paper=paper_marker(monkeypatch) is not None)
        await c.get_account()
        assert c.session.permit is not None
        if sent:
            await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-dtr-1"))
        else:
            with pytest.raises(BrokerError, match="day-trade reserve"):
                await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-dtr-1"))
        assert len(ib.placed) == (1 if sent else 0)
        await c.aclose()
    run(go())


def test_r4_delivered_sma_binds_at_the_final_send(monkeypatch):
    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows(SMA="300")), regime="regt", paper=paper_marker(monkeypatch) is not None)
        await c.get_account()
        assert c.session.permit is not None and c.session.permit.funds > 1000
        with pytest.raises(BrokerError, match="SMA is insufficient"):
            await c.submit_order(req(qty=10, limit_price=50.0, client_order_id="sa-sma-1"))
        await c.submit_order(req(qty=5, limit_price=50.0, client_order_id="sa-sma-2"))   # 250 + fee fits
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_r4_re_entry_of_a_symbol_sold_today_with_an_unknown_count_is_refused_at_send(monkeypatch):
    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "values", _regt_rows()), regime="regt", paper=paper_marker(monkeypatch) is not None)
        sold = [{"transaction_time": ib.now.isoformat(), "side": "sell", "symbol": "SPYX", "order_id": "9",
                 "asset_class": "us_equity"}]
        c.fills.activities = lambda *a, **k: sold
        c.fills.persistent = False                                 # own count unknown
        await c.get_account()
        assert c.session.permit is not None
        with pytest.raises(BrokerError, match="unreconciled"):
            await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-re-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_r4_option_openings_are_refused_on_an_underlying_traded_today_or_when_unknown():
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.entry_permit import EntryPermit

    c = SimpleNamespace(session=SimpleNamespace(permit=None), _option_write_gate=lambda op: None)
    occ = ["XSP261218P00500000", "XSP261218P00490000"]
    for today in (None, frozenset({"XSP"})):
        c.session.permit = EntryPermit(1, 1, "cash", D(1000), 0.0, 1.0, options_today=today)
        with pytest.raises(BrokerError, match="option"):
            IbkrClient._option_entry_gate(c, "submit_raw_order", occ)
    c.session.permit = EntryPermit(1, 1, "cash", D(1000), 0.0, 1.0, options_today=frozenset({"AAA"}))
    IbkrClient._option_entry_gate(c, "submit_raw_order", occ)        # another underlying: allowed


# ------------------------------------------------------- R3: exclusive-mode ledger scope

def test_r3_foreign_activity_latch_survives_a_restart_until_an_operator_clears_it(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    async def up():
        ib, c = make()
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")     # the durable id map
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow")
        ib.positions = [Position(LIVE, stock(), 2, 40.0)]
        assert await c.connect()
        return ib, c

    async def go():
        ib, c = await up()
        await c.get_account()
        assert c.session.permit is not None
        c._on_order(_foreign_buy(ib))
        c.skip += 6
        await c.get_account()
        assert c.session.permit is None and "foreign activity" in c.session.entry_blocks["account_proof"]
        await c.aclose()
        ib2, c2 = await up()                                     # new process, empty broker reads
        await c2.get_account()                                   # a restart does not forget it
        assert c2.session.permit is None and "foreign activity" in c2.session.entry_blocks["account_proof"]
        with pytest.raises(ValueError):
            c2.clear_foreign_activity(by=" ")
        assert c2.clear_foreign_activity(by="operator") == 1
        await c2.get_account()
        assert c2.session.permit is not None
        await c2.aclose()
    run(go())


@pytest.mark.parametrize("configured, live", [(18, 18), (17, 18)])
def test_r3_a_client_id_other_than_the_pinned_17_leaves_the_scope_unknown(configured, live):
    async def go():
        ib, c = await _connected()
        c.settings = c.session.settings = dataclasses.replace(c.settings, client_id=configured)
        ib.client.clientId = live
        await c.get_account()
        assert c.session.permit is None
        assert "ledger scope unknown" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_r3_settings_marker_not_verified_by_operator_leaves_the_scope_unknown():
    from stock_agent.ibkr.gateway_marker import MarkerState

    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c.session.permit is not None
        c.session._marker = lambda path: MarkerState("unverified", "gateway settings no longer verified")
        await c.get_account()
        assert c.session.permit is None
        assert "ledger scope unknown: gateway settings not attested" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_r3_a_latch_write_failure_still_stops_entries_and_exits_still_go():
    async def go():
        ib, c = await _connected()
        await c.get_account()

        def broken(*a, **k):
            raise OSError("disk full")
        c.orders.latch_foreign = broken
        t = _foreign_buy(ib)
        ib.fill(t, 1, 60.0, "0000g.01")
        c._journal(t.fills[-1])
        assert "foreign_activity" in c.session.entry_blocks and c.session.permit is None
        await c.submit_order(_sell())                                   # exits still go
        await c.aclose()
    run(go())


# -------------------------------------------------- R2: durable write-ahead entry intents

def _durable(tmp_path, **kw):
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    async def up():
        ib, c = make(**kw)
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow")
        assert await c.connect()
        return ib, c
    return up


def test_r2_an_ack_lost_order_stays_reserved_across_a_restart_with_empty_reads(tmp_path):
    """Risk's repro: 120 x 50 sent, the ack never comes, the process restarts and IBKR's
    reads show nothing. Without the write-ahead intent the new permit was 9,800 and a second
    100 x 50 buy went, 1,322 over the cap."""
    async def go():
        ib, c = await _durable(tmp_path, ack="")()
        await c.get_account()
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=120, limit_price=50.0, client_order_id="sa-lost-1"))
        assert len(ib.placed) == 1
        await c.aclose()
        ib2, c2 = await _durable(tmp_path)()                       # empty reads
        await c2.get_account()
        first = D(6000) + stock_fee_reserve(D(120), D(50), D(1))
        assert c2.session.permit.funds == D(9800) - first
        with pytest.raises(BrokerError, match="permits"):
            await c2.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-second-1"))
        assert ib2.placed == []
        assert c2.clear_intents(by="operator", client_order_id="sa-lost-1") == 1   # checked at IBKR
        await c2.get_account()
        assert c2.session.permit.funds == D(9800)
        await c2.aclose()
    run(go())


def test_r2_an_intent_seen_open_at_ibkr_by_our_ids_is_resolved_and_counted_once(tmp_path):
    async def go():
        ib, c = await _durable(tmp_path)()
        await c.get_account()
        await c.submit_order(req(qty=20, limit_price=50.0, client_order_id="sa-open-r2"))
        t = ib._trades[-1]
        await c.aclose()
        ib2, c2 = await _durable(tmp_path)()
        ib2._trades.append(t)                                      # still working at IBKR
        await c2.get_account()
        assert c2.session.permit.funds == D(9800) - D(1000) - stock_fee_reserve(D(20), D(50), D(1))
        assert c2.orders.open_intents() == {}
        await c2.aclose()
    run(go())


def test_r2_a_foreign_order_with_our_ref_does_not_resolve_the_intent(tmp_path):
    async def go():
        ib, c = await _durable(tmp_path, ack="")()
        await c.get_account()
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=20, limit_price=50.0, client_order_id="sa-typed-1"))
        await c.aclose()
        ib2, c2 = await _durable(tmp_path)()
        fake = _foreign_buy(ib2, qty=1, lmt=1.0)
        fake.order.orderRef = "sa-typed-1"                         # typed in TWS, client 0
        await c2.get_account()
        assert "sa-typed-1" in c2.orders.open_intents()
        await c2.aclose()
    run(go())


def test_r2_write_ahead_failure_means_no_send():
    async def go():
        ib, c = await _connected()
        await c.get_account()

        def broken(*a, **k):
            raise OSError("disk full")
        c.orders.reserve_intent = broken
        with pytest.raises(BrokerError, match="write-ahead reservation not saved"):
            await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-wal-1"))
        assert ib.placed == [] and c.session.permit_spent == 0 and "sa-wal-1" not in c.session.sent_unseen
        await c.submit_order(_sell())                                # exits still go
        await c.aclose()
    run(go())


# ------------------------------------- R2 / runtime review: the hold book survives restarts

async def _restart_fill_scenario(tmp_path, *, restart: bool):
    """Runtime reviewer's probe (test_harness, a6b9647): a fill, then a process restart
    before and after the summary reflects it."""
    from stock_agent.ibkr.client import IbkrClient
    from tests.test_ibkr_equity import skip_clock

    ib, c = make()
    assert await c.connect()
    for _ in range(1):
        c.skip += 10
        await c.get_account()
    await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-a"))
    t = ib._trades[-1]
    f = ib.fill(t, 100, 50.0, "0000e.01")
    f.commissionReport = CommissionReport("0000e.01", 1.0, "USD")
    c._on_commission(None, f, f.commissionReport)
    if restart:
        await c.aclose()
        ib.connected = False
        c2 = IbkrClient(ib=ib, settings=c.settings, order_store=c.orders, poll_s=0.01, clock=lambda: ib.now)
        skip_clock(c2)
        assert await c2.connect()
        c = c2

    async def refresh():
        for _ in range(3):
            c.skip += 10
            await c.get_account()
        return None if c.session.permit is None else c.session.permit.funds
    before = await refresh()
    ib.values = [r for r in proven_rows(LIVE, nlv="10000", cash="4999") if r.tag != "GrossPositionValue"]
    ib.values.append(AccountValue(LIVE, "GrossPositionValue", "5000", "USD"))
    ib.positions = [Position(LIVE, t.contract, 100, 50.0)]
    after = await refresh()
    held = c.holds.held()
    await c.aclose()
    return before, after, held


def test_r2_a_restart_neither_frees_an_unreflected_fill_nor_holds_a_reflected_one_twice(tmp_path):
    ref = run(_restart_fill_scenario(tmp_path, restart=False))
    got = run(_restart_fill_scenario(tmp_path, restart=True))
    assert got[0] is not None and got[0] <= D(9800) - D(5001)          # not freed
    assert got == ref and got[2] == 0                                  # released exactly once


def test_r2_an_unreadable_hold_book_refuses_entries():
    async def go():
        ib, c = make()
        c.orders.put_state("ibkr_hold_book", "{not json", at=__import__("datetime").datetime.now())
        assert await c.connect()
        await c.get_account()
        assert c.session.permit is None and "hold book unreadable" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())
