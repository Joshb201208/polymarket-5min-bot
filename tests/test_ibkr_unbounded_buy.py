"""Lead check (3 Dec 2026): a market BUY, or a BUY whose limit is missing, non-finite,
UNSET_DOUBLE, non-positive or unbounded, is refused by name before any cost arithmetic.
The real-SDK case uses ib_async's own default Order (lmtPrice = UNSET_DOUBLE)."""

from __future__ import annotations

import math

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.client import IbkrClient
from stock_agent.ibkr.ib_types import REAL_IB_ASYNC, Order
from tests.test_ibkr_equity import _MARKER, _gateway_marker, make, req, run  # noqa: F401

UNSET = 1.7976931348623157e308


@pytest.mark.parametrize("kw", [dict(type="market", limit_price=None), dict(type="limit", limit_price=UNSET),
                                dict(type="limit", limit_price=math.inf), dict(type="limit", limit_price=1e10)])
def test_an_unbounded_buy_is_refused_by_name_before_any_cost(kw, monkeypatch):
    async def go():
        ib, c = make()
        assert await c.connect()
        await c.get_account()
        import stock_agent.ibkr.client as cm

        def no_cost(*a, **k):
            raise AssertionError("cost arithmetic ran for an unbounded BUY")
        monkeypatch.setattr(cm, "stock_fee_reserve", no_cost)
        r = req(**kw) if kw["type"] == "market" else req().model_copy(update=kw)
        with pytest.raises(BrokerError, match="no bounded all-in cost") as e:
            await c.submit_order(r)
        assert e.value.kind == "guard" and ib.placed == []
        await c.aclose()
    run(go())


def test_the_sdk_default_order_has_no_bounded_cost():
    """On the real SDK, Order().lmtPrice is UNSET_DOUBLE: never priced (no InvalidOperation)."""
    o = Order()
    o.action, o.orderType, o.totalQuantity = "BUY", "MKT", 1
    if REAL_IB_ASYNC:
        assert o.lmtPrice == UNSET
    assert IbkrClient._order_cost(o) is None and IbkrClient._margin_use(o, "SPYX") is None
