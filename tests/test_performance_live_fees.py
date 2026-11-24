"""Stock-side real commissions in realised P&L (lead ruling 1). Synthetic shapes only."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from stock_agent.performance import realised_fifo


def _f(i, side, qty, px, *, fee="absent", ccy="USD", oid=None, ts="2026-11-02T15:00:00Z", sym="AAA"):
    a = {"id": f"e{i}", "activity_type": "FILL", "symbol": sym, "side": side, "qty": str(qty), "price": str(px),
         "order_id": oid or f"o{i}", "transaction_time": ts}
    if fee != "absent":
        a["commission"], a["commission_currency"] = fee, ccy
    return a


def test_alpaca_fills_without_commission_are_unchanged():
    r = realised_fifo([_f(1, "buy", 10, 100), _f(2, "sell", 10, 110, ts="2026-11-03T15:00:00Z")])
    assert r.total == D(100) and r.commissions == 0 and r.commissions_final


def test_real_commissions_come_off_the_lot_pnl():
    r = realised_fifo([_f(1, "buy", 10, 100, fee="1.10"), _f(2, "sell", 10, 110, fee="1.20", ts="2026-11-03T15:00:00Z")])
    assert r.total == D("97.70") and r.commissions == D("2.30") and r.commissions_final
    assert r.between("AAA") == D("97.70")


def test_missing_report_charges_the_provisional_minimum_once_per_order(monkeypatch):
    monkeypatch.setenv("LIVE_MIN_STOCK_FEE_PER_ORDER_USD", "1.00")
    acts = [_f(1, "buy", 5, 100, fee=None, oid="o1"), _f(2, "buy", 5, 100, fee=None, oid="o1"),
            _f(3, "sell", 10, 110, fee="1.00", ts="2026-11-03T15:00:00Z")]
    r = realised_fifo(acts)
    assert r.commissions == D("2.00") and r.provisional_orders == ["o1"] and not r.commissions_final
    assert r.total == D("98.00")
    acts[0]["commission"] = acts[1]["commission"] = "0.40"            # report lands: re-scored
    r = realised_fifo(acts)
    assert r.commissions_final and r.commissions == D("1.80") and r.total == D("98.20")


def test_non_usd_fee_is_never_added_as_usd():
    acts = [_f(1, "buy", 10, 100, fee="2.00", ccy="SGD"), _f(2, "sell", 10, 110, fee="1.00", ts="2026-11-03T15:00:00Z")]
    r = realised_fifo(acts)
    assert r.unknown_currencies == ["SGD"] and r.provisional_orders == ["o1"]
    assert r.commissions == D("2.00")                                  # USD minimum, not "2.00 SGD"
    at = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
    r = realised_fifo(acts, fx_to_usd={"SGD": SimpleNamespace(usd_per_unit=D("0.75"), at=at)})
    assert r.commissions_final and r.commissions == D("2.50") and r.total == D("97.50")
    stale = datetime(2026, 10, 1, tzinfo=timezone.utc)
    r = realised_fifo(acts, fx_to_usd={"SGD": SimpleNamespace(usd_per_unit=D("0.75"), at=stale)})
    assert not r.commissions_final                                     # a rate from another time is not used


def test_partial_close_splits_the_opening_fee():
    r = realised_fifo([_f(1, "buy", 10, 100, fee="2.00"), _f(2, "sell", 4, 110, fee="1.00", ts="2026-11-03T15:00:00Z")])
    assert r.total == D("40") - D("0.80") - D("1.00")
