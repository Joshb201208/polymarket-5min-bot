"""Hand-written synthetic TWS account values; no customer or vendor exports."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from stock_agent.ibkr.account_map import map_account
from stock_agent.margin_capacity import ENTRY_BUFFER, MarginRegime

NOW = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Value:
    tag: str
    value: str
    currency: str = "USD"
    account: str = "synthetic-fixture"


def rows(**override):
    values = {
        "NetLiquidation": "122000", "TotalCashValue": "-2000", "SettledCash": "300",
        "BuyingPower": "107000", "EquityWithLoanValue": "114000", "InitMarginReq": "45000",
        "MaintMarginReq": "66300", "AvailableFunds": "69000", "ExcessLiquidity": "47700",
        "FullInitMarginReq": "71000", "FullMaintMarginReq": "71000",
        "FullAvailableFunds": "43000", "FullExcessLiquidity": "43000",
        "LookAheadInitMarginReq": "102000", "LookAheadMaintMarginReq": "77000",
        "LookAheadAvailableFunds": "12000", "LookAheadExcessLiquidity": "37000",
        "SMA": "19000", "Cushion": "0.391", "TradingType-S": "RegT", "AccountReady": "true",
        "DayTradesRemaining": "3",
        "LookAheadNextChange": (NOW + timedelta(hours=4)).isoformat(),
    } | override
    text = {"TradingType-S", "AccountReady", "LookAheadNextChange", "Cushion"}
    return [Value(k, v, "" if k in text else "USD") for k, v in values.items() if v is not None]


def test_reg_t_reported_stock_power_is_not_options_money_or_liquidation_headroom():
    account = map_account(rows(), at=NOW)
    assert account.equity == 122_000 and account.cash == -2_000 and account.buying_power == 107_000
    assert account.options_buying_power is None and account.overnight_buying_power is None
    assert account.margin_enabled_at_broker and account.margin_excess == D(47700)
    cap = account.margin_capacity.project(NOW, borrowing=True)
    assert (cap.option_funds, cap.stock_funds, cap.excess, cap.sma) == (D(12000), D(12000), D(37000), D(19000))
    assert cap.reserve(funding=D(510), maintenance=D(510)).excess > ENTRY_BUFFER * D(122000)
    assert cap.reserve(funding=D(510), maintenance=D(6500)).excess == ENTRY_BUFFER * D(122000)
    assert cap.reserve(funding=D(510), maintenance=D(7000)).excess < ENTRY_BUFFER * D(122000)
    assert cap.reserve(funding=D(19000), maintenance=D(1)).deficiency(D(122000))


def test_cash_and_portfolio_margin_do_not_inherit_stock_or_sma_leverage():
    cash = map_account(rows(**{"TradingType-S": "Cash", "TotalCashValue": "6000", "SMA": None}), at=NOW)
    assert not cash.margin_enabled_at_broker
    assert cash.margin_capacity.project(NOW, borrowing=True).option_funds == D(300)
    pm = map_account(rows(**{"TradingType-S": "PortfolioMargin", "SMA": None}), at=NOW)
    assert pm.margin_capacity.regime is MarginRegime.PORTFOLIO
    cap = pm.margin_capacity.project(NOW, borrowing=True)
    assert cap.sma is None and not cap.deficiency(D(122000)) and cap.deficiency(D(99_999))
    assert pm.margin_capacity.project(NOW, borrowing=False).option_funds == D(300)


@pytest.mark.parametrize("override", (
    {"TradingType-S": "Margin"},
    {"LookAheadAvailableFunds": None},
    {"LookAheadExcessLiquidity": "1.7976931348623157E308"},
    {"Cushion": "39.1"},
    {"AccountReady": "false"},
    {"SMA": None},
    {"LookAheadNextChange": "16:00"},
))
def test_unverified_margin_is_not_a_fallback_cash_or_buying_power_balance(override):
    account = map_account(rows(**override), at=NOW)
    assert account.margin_capacity.project(NOW, borrowing=True) is None


def test_missing_lookahead_after_transition_and_stale_or_foreign_source_cannot_enable_trading():
    account = map_account(rows(), at=NOW)
    assert account.margin_capacity.project(NOW + timedelta(seconds=211), borrowing=True) is None
    assert replace(account.margin_capacity, lookahead_next_change=NOW).project(NOW, borrowing=True) is None
    eur = map_account([*rows(), Value("CashBalance", "1000", "EUR")], at=NOW)
    assert eur.margin_capacity.project(NOW, borrowing=True) is None
    conflict = map_account([*rows(), Value("BuyingPower", "999999")], at=NOW)
    assert conflict.margin_capacity.project(NOW, borrowing=True) is None
    with pytest.raises(ValueError, match="identity"):
        map_account([*rows(), Value("BuyingPower", "99999", account="other-synthetic")], at=NOW)


def test_projected_deficit_never_gets_floored_to_zero():
    capacity = map_account(rows(LookAheadExcessLiquidity="-25"), at=NOW).margin_capacity
    projected = capacity.project(NOW, borrowing=True)
    assert projected.excess == D(-25) and projected.deficiency(D(122000))


@pytest.mark.parametrize(("remaining", "paused"), (("3", False), ("2", False), ("1", True), ("0", True),
                                                   ("-1", False), ("-2", True), (None, True)))
def test_broker_day_trade_counter_keeps_the_last_slot_for_risk(remaining, paused):
    capacity = map_account(rows(DayTradesRemaining=remaining), at=NOW).margin_capacity
    assert capacity.project(NOW, borrowing=True).day_trade_brake() is paused


def test_foreign_cash_allows_only_proved_settled_usd_even_with_positive_other_currency():
    account = map_account([*rows(), Value("CashBalance", "250", "USD"), Value("CashBalance", "500", "SGD")],
                          at=NOW)
    projected = account.margin_capacity.project(NOW, borrowing=True)
    assert projected.foreign_cash_present and projected.option_funds == D(250)
