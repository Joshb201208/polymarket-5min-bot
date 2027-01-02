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


# --- detached parent (lead / Risk / Security, 31 Dec 2026) ---------------------------------


def test_the_real_sdk_turns_an_empty_wire_parent_field_into_int_zero_at_both_callbacks():
    """A known limit, pinned on purpose. ib_async 2.1.0 decodes an EMPTY parentId field as
    int 0 before any hook of ours sees it, at both callbacks: orderStatus through
    Decoder.wrap (``int(field or 0)``), openOrder through Decoder.parse (``int(v) if v else
    field.default``, the default 0). So at our hooks an empty wire field and a sent "0" are
    the same "SDK-normalized zero"; the detached-parent proof therefore never rests on the
    zero alone (tests/test_ibkr_detached_stop.py). If an SDK upgrade changes this, this test
    fails and the rule must be re-decided, not silently changed."""
    import inspect

    ib_async = pytest.importorskip("ib_async")
    if not ib_types.REAL_IB_ASYNC:
        pytest.skip("needs the real ib_async decoder")
    from ib_async import Contract, Order, OrderState
    from ib_async.decoder import Decoder
    from tests.test_ibkr_stage2_bracket import _sdk_taps

    _ib_async, ib, me = _sdk_taps()
    dec = Decoder(ib.wrapper, 176)
    # orderStatus: message id 3, then its 11 fields with parentId (the 7th) empty
    dec.interpret(["3", "11", "PreSubmitted", "0", "1", "0", "101", "", "0", "4", "", ""])
    rx = me._raw_stop[(4, 11)]
    assert type(rx["parent_id"]) is int and rx["parent_id"] == 0
    # openOrder: the decoder assigns the wire string to o.parentId, then parse() coerces it
    src = inspect.getsource(Decoder.openOrder)
    assert "o.parentId," in src and "self.parse(o)" in src
    o = Order(orderId=11, clientId=4, permId=101, account="MOCK", orderRef="ref-sl", action="SELL", orderType="STP",
              totalQuantity=1, tif="GTC")
    o.parentId = ""                                   # the empty wire field, as decoded before parse()
    dec.parse(o)
    assert type(o.parentId) is int and o.parentId == 0
    ib.wrapper.openOrder(11, Contract(conId=99, secType="STK", symbol="MOCK"), o, OrderState(status="PreSubmitted"))
    (row,) = [r for r in me._raw_open_log if r["order_id"] == 11]
    assert type(row["parent_id"]) is int and row["parent_id"] == 0
    assert ib_async.__version__ == "2.1.0"
