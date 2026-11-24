"""pnl_live_equiv model v1 and the dated Alpaca fee schedule. Synthetic round numbers only."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from stock_agent.options_fees import SCHEDULES, option_fees, schedule_for
from stock_agent.options_haircut import (
    HAIRCUT_MODEL_VERSION,
    MODEL_FEE_FLOOR_PER_CONTRACT,
    Execution,
    LegFill,
    LegQuote,
    Settlement,
    execution_cash,
    pnl_live_equiv,
)

T0 = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=10)
SP, LP = "XYZ261218P00100000", "XYZ261218P00095000"  # 5-wide put credit spread
LC, SC = "XYZ261218C00100000", "XYZ261218C00105000"  # 5-wide call debit spread


def q(bid, ask, at=T0):
    return LegQuote(bid=bid, ask=ask, ts=at)


def credit_open(units=1, sell_px=2.10, buy_px=1.00, grade="delayed", at=T0):
    return Execution("open", at, units, grade, [
        LegFill(SP, "sell", 1, sell_px, q(2.00, 2.20, at)),
        LegFill(LP, "buy", 1, buy_px, q(0.90, 1.10, at)),
    ])


def credit_close(units=1, grade="delayed", at=T1):
    return Execution("close", at, units, grade, [
        LegFill(SP, "buy", 1, 0.50, q(0.40, 0.60, at)),
        LegFill(LP, "sell", 1, 0.15, q(0.10, 0.20, at)),
    ])


# ---------------------------------------------------------------- fees

def test_fee_schedule_figures_match_the_17_nov_2026_pdf():
    s = schedule_for(date(2026, 11, 24))
    assert s.effective == date(2026, 11, 17)
    assert "BrokFeeSched.pdf" in s.source
    assert (s.commission_per_contract, s.orf_per_contract, s.occ_per_contract) == (0.0, 0.015, 0.025)
    assert (s.cat_per_share, s.taf_per_contract_sell, s.sec_rate_sell) == (0.000003, 0.0, 0.0000206)
    assert s.index_option_fee_per_contract == 0.50


def test_fees_buy_and_sell():
    # buy 10 contracts: (0.015 + 0.025 + 0.0003) x 10
    assert option_fees(10, "buy", 2.00) == pytest.approx(0.403)
    # sell adds SEC 0.0000206 x 2.00 x 100 x 10
    assert option_fees(10, "sell", 2.00) == pytest.approx(0.403 + 0.0412)
    assert option_fees(1, "buy", 1.00, index_option=True) == pytest.approx(0.5403)


def test_fees_before_first_schedule_use_first_row_and_bad_input_raises():
    assert schedule_for(date(2010, 1, 4)) is SCHEDULES[0]
    with pytest.raises(ValueError):
        option_fees(1, "short", 1.0)
    with pytest.raises(ValueError):
        option_fees(-1, "buy", 1.0)


# ---------------------------------------------------------------- haircut

def test_credit_spread_open_and_close_hand_computed():
    # open: M = 2.10-1.00 = 1.10, N = 2.00-1.10 = 0.90, A = 1.10 -> min(1.10, 1.00) = 1.00
    cash, paper, fees = execution_cash(credit_open())
    assert cash == pytest.approx(100.0)
    assert paper == pytest.approx(110.0)
    assert fees == pytest.approx(2 * MODEL_FEE_FLOOR_PER_CONTRACT)
    # close: M = -0.50+0.15 = -0.35, N = -0.60+0.10 = -0.50 -> -0.425
    r = pnl_live_equiv([credit_open(), credit_close()], max_loss=400.0)
    assert r.scorable and r.version == HAIRCUT_MODEL_VERSION == "v1"
    assert r.pnl == pytest.approx(100.0 - 42.5 - 2.60)
    assert r.r_multiple == pytest.approx(54.9 / 400.0)
    assert r.paper_pnl == pytest.approx(110.0 - 35.0)


def test_realtime_grade_uses_quarter_lambda():
    cash, _, _ = execution_cash(credit_open(grade="realtime"))
    assert cash == pytest.approx((1.10 - 0.25 * 0.20) * 100)


def test_grade_is_per_execution_not_inherited_from_entry():
    """A realtime entry closed on an indicative quote gets lambda 0.50 on the close.
    Callers must pass each order's own grade; the entry grade must not be reused."""
    r = pnl_live_equiv([credit_open(grade="realtime"), credit_close(grade="indicative")], max_loss=400.0)
    # open 1.10 - 0.25*0.20 = 1.05; close -0.35 - 0.50*0.15 = -0.425
    assert r.pnl == pytest.approx(105.0 - 42.5 - 2.60)
    optimistic = pnl_live_equiv([credit_open(grade="realtime"), credit_close(grade="realtime")], max_loss=400.0)
    assert optimistic.pnl == pytest.approx(105.0 - 38.75 - 2.60) and optimistic.pnl > r.pnl


def test_same_order_slices_are_scored_per_slice_not_averaged():
    """Reference for the ledger: one order fills 1 x $4 then 1 x $6 with the market at $5,
    closed 2 x $5. Per slice the $4 buy cannot beat the market (scored $5) and the $6 buy
    keeps its worse price, so P&L is -$100 - fees. Averaging the order to 2 x $5 first
    would hide the slippage and report -$2.60."""
    mkt = q(5.00, 5.00)
    slices = [Execution("open", T0, 1, "realtime", [LegFill(LC, "buy", 1, px, mkt)]) for px in (4.00, 6.00)]
    close = Execution("close", T1, 2, "realtime", [LegFill(LC, "sell", 1, 5.00, q(5.00, 5.00, T1))])
    r = pnl_live_equiv([*slices, close], max_loss=1000.0)
    assert r.scorable and r.pnl == pytest.approx(-102.60)
    averaged = Execution("open", T0, 2, "realtime", [LegFill(LC, "buy", 1, 5.00, mkt)])
    assert pnl_live_equiv([averaged, close], max_loss=1000.0).pnl == pytest.approx(-2.60)


def test_quote_after_fill_or_older_than_window_is_unscorable():
    later = Execution("open", T0, 1, "delayed", [
        LegFill(SP, "sell", 1, 2.10, q(2.00, 2.20, T0 + timedelta(seconds=1))),
        LegFill(LP, "buy", 1, 1.00, q(0.90, 1.10, T0)),
    ])
    r = pnl_live_equiv([later, credit_close()], max_loss=400.0)
    assert not r.scorable and "after fill" in r.reason
    old = Execution("open", T0, 1, "delayed", [
        LegFill(SP, "sell", 1, 2.10, q(2.00, 2.20, T0 - timedelta(seconds=121))),
        LegFill(LP, "buy", 1, 1.00, q(0.90, 1.10, T0)),
    ])
    r = pnl_live_equiv([old, credit_close()], max_loss=400.0)
    assert not r.scorable and "stale" in r.reason
    edge = Execution("open", T0, 1, "delayed", [
        LegFill(SP, "sell", 1, 2.10, q(2.00, 2.20, T0 - timedelta(seconds=120))),
        LegFill(LP, "buy", 1, 1.00, q(0.90, 1.10, T0)),
    ])
    assert pnl_live_equiv([edge, credit_close()], max_loss=400.0).scorable


def test_paper_fill_worse_than_model_is_kept():
    # paper sold the short at 1.95, below the bid: A = 0.95 < model 1.00
    cash, paper, _ = execution_cash(credit_open(sell_px=1.95))
    assert cash == pytest.approx(95.0) == pytest.approx(paper)


def test_paper_fill_better_than_mid_cannot_inflate():
    cash, paper, _ = execution_cash(credit_open(sell_px=2.30))
    assert paper == pytest.approx(130.0)
    assert cash == pytest.approx(100.0)


def test_debit_call_spread_at_two_dollars():
    op = Execution("open", T0, 2, "indicative", [
        LegFill(LC, "buy", 1, 3.00, q(2.90, 3.10)),
        LegFill(SC, "sell", 1, 1.00, q(0.90, 1.10)),
    ])
    # M = -2.00, N = -2.20, model = -2.10 per share, 2 units
    cash, paper, fees = execution_cash(op)
    assert cash == pytest.approx(-420.0)
    assert paper == pytest.approx(-400.0)
    assert fees == pytest.approx(4 * 0.65)
    # held to expiry: long call worth $3 intrinsic x 100 x 2, short call expires worthless
    st = [Settlement("exercise", LC, 2, 600.0, True), Settlement("expiry", SC, 2, 0.0, True)]
    r = pnl_live_equiv([op], st, max_loss=420.0)
    assert r.scorable
    assert r.pnl == pytest.approx(-420.0 + 600.0 - 2.60)


def test_partial_fill_three_of_five_scored_on_filled_units():
    r = pnl_live_equiv([credit_open(units=3), credit_close(units=3)])
    assert r.pnl == pytest.approx(3 * (100.0 - 42.5) - 2 * 6 * 0.65)


def test_partial_close_leaves_structure_unscorable_until_flat():
    r = pnl_live_equiv([credit_open(units=3), credit_close(units=2)])
    assert not r.scorable and r.pnl is None and "not flat" in r.reason
    r = pnl_live_equiv([credit_open(units=3), credit_close(units=2), credit_close(units=1, at=T1 + timedelta(minutes=5))])
    assert r.scorable


def test_close_more_than_open_is_unscorable():
    r = pnl_live_equiv([credit_open(units=1), credit_close(units=2)])
    assert not r.scorable and "exceeds" in r.reason


@pytest.mark.parametrize("quote,why", [
    (None, "missing"),
    (LegQuote(2.30, 2.20, T0), "crossed"),
    (LegQuote(2.00, 2.20, T0 - timedelta(minutes=10)), "stale"),
    (LegQuote(None, 2.20, T0), "missing"),
    (LegQuote(0.0, 0.0, T0), "invalid"),
])
def test_bad_quotes_make_structure_unscorable(quote, why):
    op = Execution("open", T0, 1, "delayed", [
        LegFill(SP, "sell", 1, 2.10, quote),
        LegFill(LP, "buy", 1, 1.00, q(0.90, 1.10)),
    ])
    r = pnl_live_equiv([op, credit_close()])
    assert not r.scorable and r.pnl is None and why in r.reason


def test_bad_quote_at_exit_is_also_unscorable():
    cl = Execution("close", T1, 1, "delayed", [
        LegFill(SP, "buy", 1, 0.50, q(0.40, 0.60, T1)),
        LegFill(LP, "sell", 1, 0.15, LegQuote(0.30, 0.20, T1)),
    ])
    assert not pnl_live_equiv([credit_open(), cl]).scorable


def test_unproved_or_duplicate_settlement_is_unscorable():
    op = credit_open()
    r = pnl_live_equiv([op], [Settlement("expiry", SP, 1, 0.0, False), Settlement("expiry", LP, 1, 0.0, True)])
    assert not r.scorable and "unproved" in r.reason
    r = pnl_live_equiv([op], [Settlement("expiry", SP, 1, 0.0, True), Settlement("expiry", SP, 1, 0.0, True),
                              Settlement("expiry", LP, 1, 0.0, True)])
    assert not r.scorable


def test_assignment_cashflow_has_no_haircut_or_fee():
    # short put assigned: caller passes the linked stock mark and fees in the cashflow
    st = [Settlement("assignment", SP, 1, -300.0, True), Settlement("expiry", LP, 1, 0.0, True)]
    r = pnl_live_equiv([credit_open()], st, max_loss=400.0)
    assert r.pnl == pytest.approx(100.0 - 300.0 - 1.30)


def test_stress_uses_natural_and_double_fees():
    r = pnl_live_equiv([credit_open(), credit_close()], stress=True)
    # open at natural 0.90, close at natural -0.50
    assert r.stress and r.pnl == pytest.approx(90.0 - 50.0 - 2 * 2 * 1.30)


def test_actual_fees_above_floor_win():
    op = credit_open()
    op = Execution(op.kind, op.at, op.units, op.grade, op.legs, actual_fees=5.0)
    _, _, fees = execution_cash(op)
    assert fees == 5.0


def test_unknown_grade_and_no_open_are_unscorable():
    assert not pnl_live_equiv([credit_open(grade="guess"), credit_close()]).scorable
    assert not pnl_live_equiv([credit_close()]).scorable
