"""Hand-written synthetic TWS account values; no customer or vendor exports."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from stock_agent.config import Config
from stock_agent.ibkr.account_map import map_account
from stock_agent.ledger import BookSnapshot
from stock_agent.margin_capacity import ENTRY_BUFFER, MarginCapacity, MarginRegime, SettledCashSource
from stock_agent.risk_manager import OptionCommitment, RiskControls, RiskManager, TradeIntent, TradeKind
from tests.test_risk_projection import buy, leg, order, snapshot, stock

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
    cash = map_account(rows(**{"TradingType-S": "Cash", "TotalCashValue": "6000", "SMA": None,
                               "GrossPositionValue": "0"}), at=NOW)
    assert not cash.margin_enabled_at_broker
    assert cash.margin_capacity.project(NOW, borrowing=True).option_funds == D(300)
    pm = map_account(rows(**{"TradingType-S": "PortfolioMargin", "SMA": None, "TotalCashValue": "6000",
                             "GrossPositionValue": "0"}), at=NOW)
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
    {"LookAheadNextChange": "16:00"},
))
def test_unverified_margin_is_not_a_fallback_cash_or_buying_power_balance(override):
    account = map_account(rows(**override), at=NOW)
    assert account.margin_capacity.project(NOW, borrowing=True) is None


def test_reg_t_without_sma_projects_and_a_delivered_sma_still_limits():
    """F5: SMA absent is not required (AvailableFunds governs); a delivered SMA <= 0 is a
    deficiency."""
    projected = map_account(rows(SMA=None), at=NOW).margin_capacity.project(NOW, borrowing=True)
    assert projected is not None and projected.sma is None and not projected.deficiency(D(122000))
    spent = map_account(rows(SMA="0"), at=NOW).margin_capacity.project(NOW, borrowing=True)
    assert spent.deficiency(D(122000))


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
                                                   ("-1", False), ("-2", True), (None, False)))
def test_broker_day_trade_counter_keeps_the_last_slot_for_risk(remaining, paused):
    capacity = map_account(rows(DayTradesRemaining=remaining), at=NOW).margin_capacity
    assert capacity.project(NOW, borrowing=True).day_trade_brake() is paused


@pytest.mark.parametrize(("equity", "broker", "own", "paused"), (
    ("24000", None, 1, False), ("24000", None, 2, True), ("24000", "-1", 2, True),   # self-cap under 25k
    ("24000", "-1", None, False),                         # unknown own count: re-entry check instead
    ("25000", "-1", 2, False), ("25000", None, 5, False),  # at/above 25k no self-cap
    ("24000", "3", 2, True), ("24000", "1", 0, True),      # either count limits
))
def test_own_day_trade_count_caps_below_25k_even_when_the_broker_says_unlimited(equity, broker, own, paused):
    nlv = D(equity)
    values = {"NetLiquidation": equity, "ExcessLiquidity": str(nlv * D(".391")), "DayTradesRemaining": broker}
    cap = replace(map_account(rows(**values), at=NOW).margin_capacity, own_day_trades=own)
    assert cap.project(NOW, borrowing=True).day_trade_brake() is paused


def test_foreign_cash_allows_only_proved_settled_usd_even_with_positive_other_currency():
    account = map_account([*rows(TotalCashValue="1000", GrossPositionValue="0"), Value("CashBalance", "250", "USD"), Value("CashBalance", "500", "SGD")],
                          at=NOW)
    projected = account.margin_capacity.project(NOW, borrowing=True)
    assert projected.foreign_cash_present and projected.option_funds == D(250)


@dataclass(frozen=True)
class CapacitySnapshot(BookSnapshot):
    watch_only_symbols: frozenset[str] = frozenset()
    foreign_order_ids: frozenset[str] = frozenset()
    margin_capacity: MarginCapacity | None = None


def live_sized_book(*holdings, orders=(), watched=frozenset(), **fields):
    raw = {
        "NetLiquidation": "10000", "TotalCashValue": "-200", "BuyingPower": "21000",
        "EquityWithLoanValue": "9500", "InitMarginReq": "6400", "MaintMarginReq": "6300",
        "FullInitMarginReq": "6800", "FullMaintMarginReq": "6400",
        "LookAheadInitMarginReq": "7400", "LookAheadMaintMarginReq": "6500",
        "AvailableFunds": "3100", "FullAvailableFunds": "2700", "LookAheadAvailableFunds": "2100",
        "ExcessLiquidity": "3200", "FullExcessLiquidity": "3100", "LookAheadExcessLiquidity": "3000",
        "SMA": "3200", "Cushion": ".32",
    } | fields
    account = map_account(rows(**raw), at=NOW)
    base = snapshot(*holdings, cash=str(account.cash), equity=str(account.equity), orders=orders)
    # the adapter sets the stream's proven currency state (F2); here: USD-only proven
    cap = replace(account.margin_capacity, currency_state="none")
    return CapacitySnapshot(**(vars(base) | {"margin_capacity": cap,
                                             "watch_only_symbols": watched, "as_of": NOW}))


def live_buy(qty="5"):
    return buy(qty=qty, signal_at=NOW, quote_at=NOW, fee=D(1))


def test_live_sized_borrowing_and_projected_margin_floor_use_broker_liquidation_headroom():
    manager = RiskManager(Config())
    book = live_sized_book()
    assert manager.margin_status(book).excess_pct == D(".30")
    result = manager.evaluate_trade(book, live_buy())
    assert result.ok, result.reasons
    assert result.after.free_cash == D(-701)
    with_order = replace(book, open_orders=(order("BETA", qty="4", done="0"),))
    tight = replace(with_order, margin_capacity=replace(book.margin_capacity, lookahead_excess=D(2600)))
    assert "margin_buffer" in manager.evaluate_trade(tight, live_buy()).reasons
    insufficient = live_sized_book(LookAheadAvailableFunds="300")
    assert manager.evaluate_trade(insufficient, live_buy()).reasons == ("buying_power_floor",)


def test_reductions_bypass_day_trade_brake_and_watch_only_holdings_count_for_risk_not_slots():
    manager = RiskManager(Config())
    managed = stock("HELD", 2, "Industrials")
    watched = stock("WATCH", 3, "Energy")
    book = live_sized_book(managed, watched, watched=frozenset({"WATCH"}), DayTradesRemaining="1")
    assert manager.evaluate_trade(book, live_buy()).reasons == ("day_trade_reserve",)
    assert manager.evaluate_trade(book, TradeIntent(TradeKind.SELL, "HELD", D(1), D(100))).ok
    assert manager.evaluate_trade(book, TradeIntent(TradeKind.SELL, "WATCH", D(1), D(100))).reasons == (
        "watch_only_position",
    )
    projected = manager.evaluate_trade(replace(book, margin_capacity=replace(book.margin_capacity,
                                                                            day_trades_remaining=-1)), live_buy())
    assert projected.ok and projected.after.gross_exposure == D(1000) and projected.after.positions == 2
    low = replace(book, margin_capacity=replace(book.margin_capacity, lookahead_excess=D(1300)))
    assert {trade.symbol for trade in manager.plan_margin_trim(low)} == {"HELD"}


def test_missing_or_expired_margin_evidence_never_falls_back_to_fake_alpaca_cash():
    manager = RiskManager(Config())
    account = live_sized_book()
    bad = replace(account, margin_capacity=replace(account.margin_capacity, at=NOW - timedelta(seconds=211)))
    assert manager.evaluate_trade(bad, live_buy()).reasons == ("broker_margin_evidence_unavailable",)
    deficit = replace(account, margin_capacity=replace(account.margin_capacity, lookahead_excess=D(-1)))
    assert manager.evaluate_trade(deficit, live_buy()).reasons == ("broker_margin_deficit",)


def test_ibkr_mode_rejects_open_if_reconcile_did_not_provide_capacity(monkeypatch):
    monkeypatch.setenv("BROKER", "ibkr")
    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)  # Config is loaded at boot and wins
    manager = RiskManager(Config())
    book = replace(live_sized_book(), margin_capacity=None)
    assert manager.evaluate_trade(book, live_buy()).reasons == ("broker_margin_evidence_unavailable",)


def test_ibkr_reserves_candidate_and_outstanding_stock_fees(monkeypatch):
    """Lead item (1): on IBKR the candidate's fee is at least the provisional reserve and
    every open stock buy (the bot's, manual or another client's) still owes its fee; both
    spend funds and erode equity and excess."""
    from stock_agent.ibkr.entry_permit import stock_fee_reserve
    book = live_sized_book()
    alpaca = RiskManager(Config()).evaluate_trade(book, live_buy())
    assert alpaca.after.free_cash == D(-701)                     # the intent's fee only
    monkeypatch.setenv("BROKER", "ibkr")
    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)
    manager = RiskManager(Config())
    candidate = stock_fee_reserve(D(5), D(100), D(1))
    result = manager.evaluate_trade(book, live_buy())
    assert result.ok, result.reasons
    assert result.after.free_cash == D(-700) - candidate
    manual = replace(book, open_orders=(order("BETA", qty="4", done="0", order_id="manual-0001"),),
                     foreign_order_ids=frozenset({"manual-0001"}))
    with_manual = manager.evaluate_trade(manual, live_buy())
    assert with_manual.after.free_cash == D(-700) - candidate - D(400) - stock_fee_reserve(D(4), D(100), D(1))


def test_an_open_buy_with_no_executable_bound_refuses_entries():
    """Lead item (3): an unknown debit fails closed for entries (exits are separate)."""
    book = replace(live_sized_book(), open_orders=(order("BETA", qty="4", done="0", limit=None),))
    assert not RiskManager(Config()).evaluate_trade(book, live_buy()).ok


def test_missing_settled_tag_uses_only_proved_usd_ledger_and_settlement_debits():
    raw = [row for row in rows() if row.tag != "SettledCash"]
    assert map_account(raw, at=NOW, usd_ledger_cash=D(400)).margin_capacity.settled_cash is None
    mapped = map_account(raw, at=NOW, usd_ledger_cash=D(400), unsettled_usd_debits=D(120))
    assert mapped.margin_capacity.settled_cash == D(280)
    assert mapped.margin_capacity.settled_cash_source is SettledCashSource.DERIVED_USD_LEDGER
    assert map_account(raw, at=NOW, usd_ledger_cash=D(400)).margin_capacity.with_unsettled_usd_debits(
        D(120),
    ) == mapped.margin_capacity
    assert map_account(rows(SettledCash="bad"), at=NOW, usd_ledger_cash=D(400),
                       unsettled_usd_debits=D(120)).margin_capacity.settled_cash is None


@pytest.mark.parametrize(("raw", "expected"), [
    ("20261215:400", D(400)),
    ("20261215:400;20261216:1300;20261217:1100;20261218:1050", D(150)),
    ("20261215:400;20261216:-100", D(-100)),
    ("20261214:400;20261215:500", None),
    ("20261216:400", None),
    ("20261215:400;20261215:900", None),
    ("20261215:400;20261216:NaN", None),
    ("20261215:400;20261301:100", None),
])
def test_settlement_schedule_uses_only_current_cash_less_downward_steps(raw, expected):
    data = [*rows(SettledCash=None), Value("SettledCashByDate", raw),
            Value("SettledCashByDate", "20261215:8888", "BASE")]
    cap = map_account(data, at=NOW).margin_capacity
    assert cap.settled_cash == expected
    if expected is not None:
        assert cap.settled_cash_source is SettledCashSource.BROKER_SETTLEMENT_SCHEDULE
    conflict = map_account([*data, Value("SettledCashByDate", "20261215:9000")], at=NOW).margin_capacity
    assert conflict.project(NOW, borrowing=False) is None


def test_missing_settled_tag_never_uses_foreign_or_aggregate_wallet():
    data = [*rows(SettledCash=None), Value("CashBalance", "200", "SGD"),
            Value("SettledCashByDate", "20261215:9000", "BASE")]
    assert map_account(data, at=NOW, usd_ledger_cash=D(400),
                       unsettled_usd_debits=D(0)).margin_capacity.settled_cash is None
    cap = map_account([*data, Value("CashBalance", "600")], at=NOW, usd_ledger_cash=D(400),
                      unsettled_usd_debits=D(50)).margin_capacity
    assert cap.settled_cash == D(550)
    assert cap.project(NOW, borrowing=True) is None    # foreign cash: cash-funded, and a derived
    #                                                    figure is never broker-certified settlement


def test_usd_settlement_schedule_caps_journal_and_rejects_unconfirmed_dates_or_segment():
    data = [*rows(SettledCash=None), Value("CashBalance", "1000"), Value("SettledCashByDate", "20261215:900")]
    assert map_account(data, at=NOW, unsettled_usd_debits=D(150)).margin_capacity.settled_cash == D(850)
    combined = [*data, Value("SettledCashByDate-S", "20261215:600")]
    assert map_account(combined, at=NOW, unsettled_usd_debits=D(150)).margin_capacity.settled_cash == D(600)
    malformed = [*data, Value("SettledCashByDate-S", "malformed")]
    assert map_account(malformed, at=NOW, unsettled_usd_debits=D(150)).margin_capacity.settled_cash is None
    utc_rollover = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    assert map_account(data, at=utc_rollover).margin_capacity.settled_cash is None


def flat_singapore_capacity(**overrides):
    values = {
        "NetLiquidation": "10000", "TotalCashValue": "10000", "CashBalance": "10000", "SettledCash": None,
        "BuyingPower": "20000", "EquityWithLoanValue": "10000",
        "InitMarginReq": "0", "MaintMarginReq": "0", "FullInitMarginReq": "0", "FullMaintMarginReq": "0",
        "AvailableFunds": "10000", "ExcessLiquidity": "10000",
        "FullAvailableFunds": "10000", "FullExcessLiquidity": "10000",
        "LookAheadNextChange": "0", "LookAheadInitMarginReq": "0", "LookAheadMaintMarginReq": "0",
        "LookAheadAvailableFunds": None, "LookAheadExcessLiquidity": None,
        "SMA": "10000", "Cushion": "1", "DayTradesRemaining": "-1",
    } | overrides
    return map_account(rows(**values), at=NOW).margin_capacity


@pytest.mark.parametrize("transition", ["0", ""])
@pytest.mark.parametrize("borrowing", [True, False])
def test_flat_singapore_no_pending_transition_uses_current_without_waiving_funding(transition, borrowing):
    cap = flat_singapore_capacity(LookAheadNextChange=transition)
    assert cap.lookahead_next_change is None
    assert cap.project(NOW, borrowing=borrowing) is None
    assert (cap.project(NOW, borrowing=borrowing, flat=True) is not None) is borrowing
    funded = cap.with_unsettled_usd_debits(D(125))
    manager = RiskManager(Config(MARGIN_ENABLED=borrowing))
    if not borrowing:
        # No SettledCash from the broker: a journal-derived figure never funds a no-borrow buy.
        assert funded.project(NOW, borrowing=False, flat=True) is None
        book = replace(snapshot(cash="10000", equity="10000", margin_capacity=funded), as_of=NOW)
        assert not manager.evaluate_trade(book, live_buy("1")).ok
        return
    assert funded.project(NOW, borrowing=borrowing, flat=True).stock_funds == D(10000)
    book = replace(snapshot(cash="10000", equity="10000", margin_capacity=funded), as_of=NOW)
    assert manager.evaluate_trade(book, live_buy("1")).ok
    assert not manager.evaluate_trade(book, live_buy("100")).ok
    low_headroom = replace(book, margin_capacity=replace(
        funded, excess=D(2510), full_excess=D(2510), cushion=D(".251"),
    ))
    assert "margin_buffer" in manager.evaluate_trade(low_headroom, live_buy("1")).reasons
    for nonflat in (replace(book, open_orders=(order("BETA", qty="1", done="0"),)),
                    replace(book, legs=(leg("BETA", 1),)),
                    replace(book, holdings=(stock("BETA", 1, "Industrials"),))):
        assert manager.evaluate_trade(nonflat, live_buy("1")).reasons == ("broker_margin_evidence_unavailable",)
    pending = RiskControls(option_commitments=(OptionCommitment("pending-opt", D(100), D(100)),))
    assert manager.evaluate_trade(book, live_buy("1"), controls=pending).reasons == (
        "broker_margin_evidence_unavailable",
    )


@pytest.mark.parametrize("overrides", [
    {"LookAheadNextChange": None},
    {"LookAheadNextChange": "00"},
    {"LookAheadNextChange": " 0 "},
    {"LookAheadNextChange": NOW.isoformat()},
    {"LookAheadInitMarginReq": "1"},
    {"LookAheadMaintMarginReq": "1", "MaintMarginReq": "1"},
    {"LookAheadAvailableFunds": "0"},
    {"LookAheadExcessLiquidity": "invalid"},
    {"FullMaintMarginReq": None},
    {"AccountReady": None},
])
def test_unknown_or_contradictory_transition_does_not_borrow_current_values(overrides):
    cap = flat_singapore_capacity(**overrides).with_unsettled_usd_debits(D(0))
    assert cap.project(NOW, borrowing=True, flat=True) is None


def test_account_stream_fx_exposes_only_exact_timestamped_usd_translation():
    rates = [Value("ExchangeRate", "1", "USD"), Value("ExchangeRate", "1", "BASE"),
             Value("ExchangeRate", ".74256", "SGD"), Value("ExchangeRate", "1.18", "EUR"),
             Value("ExchangeRate", "NaN", "GBP"), Value("ExchangeRate", "-1", "CAD"),
             Value("ExchangeRate", "1", "EUR.USD")]
    cap = map_account(rows() + rates, at=NOW).margin_capacity
    assert set(cap.fx_to_usd) == {"SGD", "EUR"}
    assert cap.fx_to_usd["SGD"].usd_per_unit == D(".74256") and cap.fx_to_usd["SGD"].at == NOW
    assert cap.fx_to_usd["EUR"].usd_per_unit == D("1.18")
    assert not map_account(rows() + rates[1:], at=NOW).margin_capacity.fx_to_usd
    explicit = rows() + [Value("BaseCurrency", "USD", ""), rates[2]]
    assert map_account(explicit, at=NOW).margin_capacity.fx_to_usd["SGD"].at == NOW


@pytest.mark.parametrize("extra", [
    [Value("BaseCurrency", "SGD", "")],
    [Value("BaseCurrency", "USD", ""), Value("BaseCurrency", "EUR", "EUR")],
    [Value("AccountReady", "false", "USD")],
    [Value("ExchangeRate", "1.01", "SGD")],
    [Value("NetLiquidation", "10000", "SGD")],
])
def test_uncertain_currency_or_capture_does_not_convert_fees(extra):
    raw = rows() + [Value("ExchangeRate", "1", "USD"), Value("ExchangeRate", ".75", "SGD")]
    assert map_account(raw + extra, at=NOW).margin_capacity.fx_to_usd == {}


# ------------------------------------------------------------------ no-borrow funding (lead ruling)


def _regt(**overrides):
    values = {"CashBalance": "10000", "TotalCashValue": "10000", "GrossPositionValue": "0"} | overrides
    return map_account(rows(**values), at=NOW).margin_capacity


def test_no_borrow_margin_account_spends_only_broker_settled_cash():
    """Risk's FX case: 200 settled USD plus 9,800 USD from a T+2 conversion shows 10,000 in
    both trade-date USD fields; an 8,000 T+1 stock buy would overdraw settled USD. With
    borrowing off only SettledCash limits it."""
    cap = _regt(SettledCash="200")
    assert cap.settled_cash_source is SettledCashSource.BROKER_SETTLED_CASH
    assert cap.project(NOW, borrowing=False).stock_funds <= D(200)
    assert cap.project(NOW, borrowing=True).stock_funds > D(200)   # borrowing on: margin path


def test_no_borrow_without_broker_settled_cash_spends_total_cash_capped_by_gross():
    """F1: with no SettledCash (IBSG) and borrowing off, TotalCashValue and 0.98 x NetLiq -
    GrossPositionValue limit spending; a settlement schedule or a journal-derived figure is
    never the limit; without GrossPositionValue there are no funds (unknown is not zero)."""
    for regime in ("REGT", "CASH"):
        base = rows(SettledCash=None, CashBalance="10000", TotalCashValue="10000", GrossPositionValue="0",
                    **{"TradingType-S": regime})
        data = [*base, Value("SettledCashByDate", "20261215:500")]
        cap = map_account(data, at=NOW).margin_capacity
        assert cap.settled_cash_source is SettledCashSource.BROKER_SETTLEMENT_SCHEDULE
        assert cap.project(NOW, borrowing=False).stock_funds == D(10000)
        derived = map_account(base, at=NOW, unsettled_usd_debits=D(9000)).margin_capacity
        assert derived.settled_cash_source is SettledCashSource.DERIVED_USD_LEDGER
        assert derived.project(NOW, borrowing=False).stock_funds == D(10000)
        held = map_account(rows(SettledCash=None, TotalCashValue="10000", GrossPositionValue="117000",
                                **{"TradingType-S": regime}), at=NOW).margin_capacity
        assert held.project(NOW, borrowing=False).stock_funds == D("2560")   # .98 x 122000 - 117000
        unknown = map_account(rows(SettledCash=None, TotalCashValue="10000", **{"TradingType-S": regime}),
                              at=NOW).margin_capacity
        assert unknown.project(NOW, borrowing=False) is None
