"""IBKR option fee bound: dated schedule, refuses unconfirmed inputs (synthetic)."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.fees import SCHEDULES, OptionFeeRoute, option_fee_bound, sell_proceeds_cap
from stock_agent.options_families import Family, View
from stock_agent.options_select import Selection, select
from tests.test_options_select import _native_quotes, _pair, make_chain, req

DAY = date(2026, 12, 1)
CBOE = OptionFeeRoute.CBOE


@pytest.mark.parametrize(("product", "route"), [
    ("XSP", None), ("XSP", "SMART"), ("SPY", "C2"), ("QQQ", CBOE), (None, CBOE), ("SPY261332C00600000", CBOE),
])
def test_unlisted_route_and_product_refuse_rather_than_guess(product, route):
    with pytest.raises(BrokerError, match="unlisted"):
        option_fee_bound(1, now=DAY, symbol=product, route=route)


def test_bound_applies_minimum_fees_and_gst():
    s = replace(SCHEDULES[-1], base_max_per_contract=Decimal("0.65"),
                exchange_max_per_contract=Decimal("0.50"), orf_per_contract=Decimal("0.01"))
    kw = {"now": DAY, "schedule": s, "symbol": "XSP", "route": CBOE}
    one = option_fee_bound(1, side="buy", **kw)
    assert one == ((Decimal("1.00") + Decimal("0.50") + Decimal("0.01") + Decimal("0.025") + Decimal("0.0003"))
                   * Decimal("1.09")).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    ten = option_fee_bound(10, side="buy", **kw)
    assert ten < one  # the minimum is per order, not per contract
    floor = option_fee_bound(1, side="sell", **kw)
    assert floor > one
    assert option_fee_bound(1, side="sell", premium=1, **kw) == floor
    assert option_fee_bound(1, side="sell", premium=150, **kw) > floor


def test_pinned_fee_epoch_uses_new_york_day():
    kw = {"symbol": "XSP 261218C00600000", "route": "CBOE"}
    for now in (date(2026, 11, 23), datetime(2026, 11, 24, 4, 59, tzinfo=UTC), date(2027, 1, 1)):
        with pytest.raises(BrokerError, match="not in force"):
            option_fee_bound(1, now=now, **kw)
    for now in (datetime(2026, 11, 24, 5, tzinfo=UTC), datetime(2027, 1, 1, 4, 59, tzinfo=UTC)):
        assert option_fee_bound(1, now=now, **kw) == Decimal("1.9487")


def test_published_bound_prices_one_lot_xsp_credit():
    quotes = {}
    for k, q in _pair("put", 2.20, 2.21, 1.00, 1.01).items():
        key = "XSP" + k[3:]
        quotes[key] = replace(q, symbol=key, underlying="XSP", xsp_settlement_verified=True)
    template = req(Family.PUT_CREDIT_SPREAD, View.BULLISH, _native_quotes(quotes))
    fee = option_fee_bound(1, now=DAY, symbol="XSP", route=CBOE)
    request = replace(template, chain=replace(template.chain, verified_pm_cash_legs=frozenset(quotes)),
                      greeks_authority="ibkr_model", realtime_only=True, fee_per_leg=fee,
                      cash_settled_index="XSP", max_friction_fraction=Decimal(".22"), max_loss_cap=500)
    assert select(replace(request, fee_per_leg=None)).reason == "fees_unavailable"
    result = select(request)
    assert isinstance(result, Selection), result
    assert len(result.legs) == 2
    assert result.expected_friction_usd == pytest.approx(2 + 4 * float(fee))


def test_published_bound_prices_one_lot_spy_debit():
    fee = option_fee_bound(1, now=DAY, symbol="SPY", route=CBOE)
    assert fee == Decimal("3.0387")
    request = req(Family.CALL_DEBIT_SPREAD, View.BULLISH, _native_quotes(make_chain(und="SPY")),
                  conviction=9, greeks_authority="ibkr_model", realtime_only=True, fee_per_leg=fee)
    assert select(replace(request, fee_per_leg=None)).reason == "fees_unavailable"
    result = select(request)
    assert isinstance(result, Selection), result
    assert len(result.legs) == 2


@pytest.mark.parametrize(("family", "leg_count"), [(Family.LONG_CALL, 1), (Family.CALL_DEBIT_SPREAD, 2)])
def test_smart_fee_admits_single_stock_call_and_debit_spread(family, leg_count):
    fee = option_fee_bound(now=DAY, symbol="XYZ", route=OptionFeeRoute.SMART, us_equity_underlying=True)
    assert fee == Decimal("3.5963")
    request = req(family, View.BULLISH, _native_quotes(make_chain(und="XYZ")), conviction=9,
                  greeks_authority="ibkr_model", realtime_only=True, fee_per_leg=fee)
    assert select(replace(request, fee_per_leg=None)).reason == "fees_unavailable"
    selected = select(request)
    assert isinstance(selected, Selection), selected
    assert len(selected.legs) == leg_count


@pytest.mark.parametrize(("symbol", "verified"), [("XYZ", False), ("SPX", False), ("XSP", True)])
def test_smart_refuses_index_or_unverified_equity(symbol, verified):
    with pytest.raises(BrokerError, match="unlisted"):
        option_fee_bound(now=DAY, symbol=symbol, route="SMART", us_equity_underlying=verified)


@pytest.mark.parametrize("now", [date(2027, 1, 1), datetime(2026, 11, 24, 4, 59, tzinfo=UTC)])
def test_smart_refuses_outside_dated_new_york_window(now):
    with pytest.raises(BrokerError, match="not in force"):
        option_fee_bound(now=now, symbol="XYZ", route="SMART", us_equity_underlying=True)


def test_smart_premium_brackets_per_order_minimum_and_sell_components():
    s = replace(SCHEDULES[-1], smart_taf_per_sell_contract=Decimal(".01"))
    kw = dict(now=DAY, symbol="XYZ", route="SMART", us_equity_underlying=True, schedule=s)
    assert option_fee_bound(1, side="buy", premium=.01, **kw) == Decimal("3.3238")
    assert option_fee_bound(10, side="buy", premium=.049, **kw) == Decimal("2.5063")
    assert option_fee_bound(10, side="buy", premium=.05, **kw) == Decimal("2.7788")
    assert option_fee_bound(10, side="buy", premium=.10, **kw) == Decimal("2.9423")
    assert option_fee_bound(10, side="buy", **kw) == Decimal("2.9423")
    assert option_fee_bound(1, side="sell", premium=1, **kw) == Decimal("3.6072")
    assert option_fee_bound(1, side="sell", premium=150, **kw) == Decimal("3.6715")


def test_dated_sell_proceeds_cap_matches_flat_section_31_reserve():
    cap = sell_proceeds_cap(DAY)
    assert Decimal("12135.92") < cap < Decimal("12135.93")
    assert cap * SCHEDULES[-1].sec_rate_sell == Decimal(".25")
    with pytest.raises(BrokerError, match="not in force"):
        sell_proceeds_cap(date(2027, 1, 1))
