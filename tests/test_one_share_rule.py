"""One-share rule for small accounts (risk_limits_engineer review contract).

An ordinary opening BUY whose tier target rounds to zero whole shares may take exactly one
share when that share's executable limit costs no more than the NEXT tier's target
(MAX_POSITION_PCT, stop-risk cap and drawdown throttle applied the same way). Never for
starters, owner entries or adds; never past the highest tier; one share is still admitted
only by the final gate with every other cap. Synthetic, round-number book (US$10,000 cash).
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.config import Config
from stock_agent.margin_capacity import MarginCapacity, MarginRegime, SettledCashSource
from stock_agent.risk_manager import DrawdownState, RiskControls, RiskManager, StarterBook, TradeKind
from tests.test_risk_projection import NOW, buy, snapshot

EQUITY = D("10000")


def _book():
    cap = MarginCapacity(
        at=NOW, currency="USD", regime=MarginRegime.CASH, equity=EQUITY, buying_power=EQUITY,
        settled_cash=EQUITY, equity_with_loan=EQUITY, initial_margin=D(0), maintenance_margin=D(0),
        available=EQUITY, excess=EQUITY, full_initial_margin=D(0), full_maintenance_margin=D(0),
        full_available=EQUITY, full_excess=EQUITY, cushion=D(1), day_trades_remaining=3, ready=True,
        no_pending_margin_change=True, settled_cash_source=SettledCashSource.BROKER_SETTLED_CASH,
        currency_state="none", total_cash=EQUITY, gross_position_value=D(0))
    return snapshot(cash="10000", equity="10000", margin_capacity=cap)


def _rm(mode="PAPER"):
    return RiskManager(Config(MARGIN_ENABLED=False, BROKER="ibkr", MODE=mode, STARTER_ALLOW_LIVE=(mode == "PAPER")))


def _controls(**kw):
    return RiskControls(starter_book=StarterBook(commitments=(), staged={}), **kw)


def _intent(price, grade, *, stop="0.07", symbol="ALFA", sector="Industrials", **kw):
    return buy(symbol, qty="1", sector=sector, price=D(price), analysis_price=D(price),
               raw_conviction=grade, effective_conviction=grade, stop_distance=D(stop), **kw)


def _qty(price, grade, *, controls=None, mode="PAPER", **kw):
    return _rm(mode).propose_equity_qty(_book(), _intent(price, grade, **kw), now=NOW,
                                        controls=controls or _controls())


# grade 7 = 5% tier (500), next tier 8 = 7% (700)
@pytest.mark.parametrize("price, want", [("700.00", 1), ("700.01", 0), ("500.01", 1), ("500.00", 1)])
def test_one_share_up_to_the_next_tier_target_inclusive(price, want):
    assert _qty(price, 7) == want
    verdict = _rm().evaluate_trade(_book(), _intent(price, 7), now=NOW, controls=_controls())
    assert verdict.ok is bool(want)
    if not want:
        assert "sizing_limit" in verdict.reasons


def test_ceiling_uses_the_executable_limit_not_the_mark():
    assert _qty("700.01", 7, mark_price=D("690")) == 0


def test_throttled_drawdown_scales_the_next_tier_ceiling_too():
    throttled = _controls(drawdown=DrawdownState(drawdown=D(".15")))
    # 5% x 0.5 = 250 target; next tier 7% x 0.5 = 350 ceiling
    assert _qty("350.00", 7, controls=throttled) == 1
    assert _qty("350.01", 7, controls=throttled) == 0


def test_highest_tier_never_spills_past_a_missing_next_tier():
    assert _qty("1000.01", 10) == 0                    # 10% = 1000, no higher tier


def test_stop_risk_cap_applies_to_the_next_tier_ceiling():
    # 12% stop: stop-risk cap 1%/0.12 = 833.33 > 7%, so the 700 ceiling holds; a 20% stop
    # caps every tier at 1%/0.20 = 5% = 500: next tier == current, no one share above it
    assert _qty("700.00", 7, stop="0.12") == 1
    assert _qty("500.01", 7, stop="0.20") == 0


def test_starters_owner_entries_and_adds_never_get_the_rule():
    assert _qty("300.01", 6) == 0                      # starter (3%), even at 5% next tier
    rm, book = _rm(), _book()
    intent = _intent("600", 7)
    projection = rm._project_book(book, _controls())
    target, held, _ = rm._stock_target(projection, intent, TradeKind.BUY, _controls())
    assert rm._one_share_ceiling(projection, intent, TradeKind.BUY, _controls(), target, held) == D("700")
    owner = replace(_controls(), owner_entry=SimpleNamespace())
    assert rm._one_share_ceiling(projection, intent, TradeKind.BUY, owner, target, held) is None
    add = replace(intent, kind=TradeKind.ADD)
    assert rm._one_share_ceiling(projection, add, TradeKind.ADD, _controls(), target, held) is None
    assert rm._one_share_ceiling(projection, intent, TradeKind.BUY, _controls(), target, D(1)) is None


def test_one_share_still_needs_every_other_cap():
    # capital floor: a 700 share on a 650 cash book is refused by the final gate
    rm = _rm()
    cap = replace(_book().margin_capacity, buying_power=D(650), settled_cash=D(650), available=D(650),
                  full_available=D(650))
    book = replace(_book(), margin_capacity=cap, cash=D(650))
    assert rm.propose_equity_qty(book, _intent("700.00", 7), now=NOW, controls=_controls()) == 0


# US$10k regression table (closes 2 Dec 2026); the one-share rule changes no cell here:
# every non-starter tier target already buys at least one share of each name.
PRICES = {"ABBV": ("286.20", "Healthcare"), "AMD": ("457.75", "Technology"), "HON": ("236.28", "Industrials"),
          "JPM": ("325.10", "Financials"), "KO": ("94.58", "Consumer Staples"), "MSFT": ("476.54", "Technology")}
TABLE = {
    (6, "0.07"): (1, 0, 1, 0, 3, 0),
    (7, "0.07"): (1, 1, 2, 1, 5, 1),
    (8, "0.07"): (2, 1, 2, 2, 7, 1),
    (9, "0.07"): (2, 1, 3, 2, 8, 1),
    (10, "0.07"): (3, 2, 4, 3, 10, 2),
    (10, "0.12"): (2, 1, 3, 2, 8, 1),
}


@pytest.mark.parametrize("grade, stop", list(TABLE))
def test_us10k_sizing_table(grade, stop):
    got = tuple(_qty(p, grade, stop=stop, symbol=s, sector=sec) for s, (p, sec) in PRICES.items())
    assert got == TABLE[(grade, stop)]


def test_us10k_live_starter_is_refused():
    assert all(_qty(p, 6, mode="LIVE", symbol=s, sector=sec) == 0 for s, (p, sec) in PRICES.items())
