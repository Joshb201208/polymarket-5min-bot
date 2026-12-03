"""Adversarial: real ib_async 2.1.0 defaults the mirror types do not reproduce.

ib_async's Order() defaults lmtPrice/auxPrice to UNSET_DOUBLE (sys.float_info.max), the
mirror to None. Decimal(str(1.79e308)) is finite, so any cost path that only checks
"is not None / > 0" carries it into stock_fee_reserve, whose quantize raises
decimal.InvalidOperation instead of refusing with a BrokerError. Run under BOTH venvs;
with the mirror the tests build the real-SDK shape explicitly (UNSET_DOUBLE fields).
Synthetic values only.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.ibkr import ib_types
from stock_agent.ibkr.client import IbkrClient
from stock_agent.ibkr.mapping import num, unset

UNSET = sys.float_info.max


def _order(**kw):
    """A real ib_async Order where installed; else the mirror forced to the SDK defaults."""
    o = ib_types.Order()
    if not ib_types.REAL_IB_ASYNC:
        o.lmtPrice, o.auxPrice = UNSET, UNSET
    for k, v in kw.items():
        setattr(o, k, v)
    return o


def test_real_sdk_order_defaults_are_unset_double_not_none():
    o = _order()
    assert o.lmtPrice == UNSET and o.auxPrice == UNSET
    assert unset(o.lmtPrice) and num(o.auxPrice) is None


@pytest.mark.parametrize("otype,aux", [("MKT", None), ("STP", 50.0), ("MOC", None)])
def test_buy_cost_of_an_unset_limit_is_unbounded_not_an_exception(otype, aux):
    o = _order(action="BUY", orderType=otype, totalQuantity=1.0, orderRef="sa-x")
    if aux is not None:
        o.auxPrice = aux
    assert IbkrClient._buy_cost(o.totalQuantity, o.lmtPrice) is None
    assert IbkrClient._order_cost(o) is None


def test_margin_use_of_an_unset_limit_is_none_not_an_exception():
    o = _order(action="BUY", orderType="MKT", totalQuantity=1.0)
    assert IbkrClient._margin_use(o, "SPY") is None


@pytest.mark.parametrize("lmt", [UNSET, -UNSET, float("inf"), float("nan"), 1e300])
def test_buy_cost_huge_or_nonfinite_limit_is_none(lmt):
    assert IbkrClient._buy_cost(Decimal(1), lmt) is None


def test_sell_fee_reserve_ignores_unset_limit_and_stop():
    o = _order(action="SELL", orderType="MKT", totalQuantity=1.0)
    got = IbkrClient._order_cost(o)
    assert got is not None and Decimal(0) < got < Decimal(100)


def test_open_debit_of_a_foreign_market_buy_with_unset_limit_is_unbounded():
    o = _order(action="BUY", orderType="MKT", totalQuantity=1.0)
    t = SimpleNamespace(order=o, orderStatus=ib_types.OrderStatus(remaining=1.0),
                        contract=SimpleNamespace(secType="STK", multiplier=""))
    assert IbkrClient._open_debit(None, t) is None


@pytest.mark.parametrize("v", [UNSET, -UNSET, 2**31 - 1 + 0.0, float("inf"), float("nan"), None, "x"])
def test_shared_price_bound_refuses_unset_and_absurd(v):
    from stock_agent.ibkr.client import _price
    assert _price(v) is None


def test_dec_treats_unset_double_as_absent():
    from stock_agent.ibkr.client import _dec
    assert _dec(UNSET) is None and _dec(-UNSET) is None and _dec("1.5") == Decimal("1.5")


def test_completed_row_with_unset_quantities_is_no_proof():
    o = _order(action="SELL", totalQuantity=UNSET, orderRef="sa-0000", permId=1000)
    o.filledQuantity = UNSET
    t = SimpleNamespace(order=o, orderStatus=ib_types.OrderStatus(status="Filled"),
                        contract=SimpleNamespace(conId=1340))
    assert IbkrClient._completed_row(t) is None


def test_unset_commission_keeps_the_fee_reserve_not_a_huge_fee():
    from stock_agent.ibkr.entry_permit import ExecBook
    book = ExecBook(fee_minimum=Decimal(1))
    book.record("0000e.01", "BOT", 1, 100, 0.0)
    before = book.held()
    book.commission("0000e.01", UNSET, 1.0)
    assert book.held() == before < Decimal(200)
