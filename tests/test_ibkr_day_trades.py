"""F5 (lead ruling, 3 Dec 2026): our own day-trade count from the executions journal."""

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from stock_agent.ibkr import day_trades
from tests.test_ibkr_margin_capacity import live_sized_book, live_buy

NOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)       # Thursday 11:00 New York


def fill(day, side, symbol="AAA", order="1", hour=15, asset="us_equity"):
    t = datetime(2026, 11 if day > 3 else 12, day, hour, 0, tzinfo=timezone.utc)
    return {"transaction_time": t.isoformat(), "side": side, "symbol": symbol, "order_id": order,
            "asset_class": asset}


def test_same_day_buy_and_sell_in_either_order_is_one_day_trade():
    acts = [fill(3, "buy", order="1"), fill(3, "sell", order="2"),               # open + close today
            fill(2, "sell", "BBB", order="3"), fill(2, "buy", "BBB", order="4"),  # sell then buy
            fill(1, "buy", "CCC", order="5")]                                   # no close: none
    assert day_trades.count(acts, NOW) == (2, frozenset({"AAA"}))


def test_two_round_trips_count_twice_and_partial_fills_of_one_order_once():
    acts = [fill(3, "buy", order="1"), fill(3, "buy", order="1"), fill(3, "sell", order="2"),
            fill(3, "buy", order="3", hour=17), fill(3, "sell", order="4", hour=18)]
    assert day_trades.count(acts, NOW)[0] == 2


def test_window_and_options_are_not_stock_day_trades():
    old = [fill(24, "buy", order="1"), fill(24, "sell", order="2")]           # Tue 24 Nov: outside
    inside = [fill(30, "buy", "BBB", order="3"), fill(30, "sell", "BBB", order="4")]  # Mon 30 Nov
    opt = [fill(3, "buy", "XSP", order="5", asset="us_option"), fill(3, "sell", "XSP", order="6", asset="us_option")]
    assert day_trades.count(old + inside + opt, NOW) == (1, frozenset())


@pytest.fixture
def ibkr(monkeypatch):
    from stock_agent.config import Config

    monkeypatch.setenv("BROKER", "ibkr")
    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)
    from stock_agent.risk_manager import RiskManager
    return RiskManager(Config())


def _small(**cap):
    book = live_sized_book()
    return replace(book, margin_capacity=replace(book.margin_capacity, **cap))


def test_unknown_own_count_refuses_only_buying_back_a_symbol_sold_today(ibkr):
    assert ibkr.evaluate_trade(_small(own_day_trades=None, sold_today=frozenset()), live_buy()).ok
    sold = _small(own_day_trades=None, sold_today=frozenset({"ALFA"}))
    assert ibkr.evaluate_trade(sold, live_buy()).reasons == ("day_trade_unreconciled",)
    unreadable = _small(own_day_trades=None, sold_today=None)
    assert ibkr.evaluate_trade(unreadable, live_buy()).reasons == ("day_trade_unreconciled",)
    known = _small(own_day_trades=0, sold_today=frozenset({"ALFA"}))        # counted: the cap governs
    assert ibkr.evaluate_trade(known, live_buy()).ok


def test_own_count_at_two_pauses_entries_under_25k_even_with_broker_unlimited(ibkr):
    book = _small(own_day_trades=2, day_trades_remaining=-1)
    assert ibkr.evaluate_trade(book, live_buy()).reasons == ("day_trade_reserve",)
    assert ibkr.evaluate_trade(_small(own_day_trades=1, day_trades_remaining=-1), live_buy()).ok


def test_client_counts_only_from_a_durable_journal_and_always_lists_todays_sales():
    from types import SimpleNamespace

    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.margin_capacity import MarginCapacity

    cap = MarginCapacity(NOW, "USD", None, D(10000))
    acts = [fill(3, "buy", order="1"), fill(3, "sell", order="2")]
    c = SimpleNamespace(fills=SimpleNamespace(activities=lambda: acts, persistent=True))
    got = IbkrClient._with_day_trades(c, cap, NOW)
    assert (got.own_day_trades, got.sold_today) == (1, frozenset({"AAA"}))
    c.fills.persistent = False
    got = IbkrClient._with_day_trades(c, cap, NOW)
    assert (got.own_day_trades, got.sold_today) == (None, frozenset({"AAA"}))

    def broken():
        raise OSError("journal unreadable")
    c.fills.activities = broken
    got = IbkrClient._with_day_trades(c, cap, NOW)
    assert (got.own_day_trades, got.sold_today) == (None, None)


def test_r4_window_is_exactly_five_nyse_business_days_over_thanksgiving():
    """Thu 3 Dec 2026: 3, 2, 1 Dec, 30 Nov, Fri 27 Nov (Thu 26 Nov is a NYSE holiday). Wed 25
    Nov is the 6th business day back: outside (a weekday window would have counted it)."""
    inside = [fill(27, "buy", "BBB", order="3"), fill(27, "sell", "BBB", order="4")]
    outside = [fill(25, "buy", order="1"), fill(25, "sell", order="2")]
    assert day_trades.count(inside + outside, NOW) == (1, frozenset())
    assert day_trades._window_start(NOW.date()) == datetime(2026, 11, 27).date()


def test_r4_outside_the_reviewed_calendar_the_count_is_unknown():
    from types import SimpleNamespace

    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.margin_capacity import MarginCapacity

    late = datetime(2029, 1, 3, 16, 0, tzinfo=timezone.utc)
    cap = MarginCapacity(late, "USD", None, D(10000))
    c = SimpleNamespace(fills=SimpleNamespace(activities=lambda: [], persistent=True))
    got = IbkrClient._with_day_trades(c, cap, late)
    assert (got.own_day_trades, got.sold_today) == (None, None)


def test_r4_option_executions_today_by_underlying():
    acts = [fill(3, "buy", "XSP261218P00500000", order="5", asset="us_option"),
            fill(2, "sell", "AAA261218P00050000", order="6", asset="us_option"),
            fill(3, "sell", "CCC", order="7")]
    assert day_trades.option_underlyings_today(acts, NOW) == frozenset({"XSP"})
