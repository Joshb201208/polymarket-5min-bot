"""Fail-before tests for the three entry-permit blockers found at 5f88479 (lead: required).

Each test is strict xfail until the fix lands. Remove the marker in the fix commit; strict
mode then fails the suite if the test still does not pass. Synthetic ids, round numbers;
the default MiniIB account (SettledCash delivered, 10000 USD)."""

from __future__ import annotations

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.contracts import bag_contract
from tests.test_ibkr_equity import _gateway_marker, make, req, run  # noqa: F401 - fixture

BLOCKER = "entry-permit blocker at 5f88479; drop this marker with the fix"


async def _proven():
    ib, c = make()
    assert await c.connect()
    await c.get_account()
    assert c.session.permit is not None
    return ib, c


async def _buy_refused(c, **kw) -> bool:
    try:
        await c.submit_order(req(**kw))
    except BrokerError:
        return True
    return False


def test_a_buy_sent_mid_refresh_is_not_spendable_again_under_the_next_permit():
    """A buy sent after the refresh's open-orders read but before account_proven is spent
    from the old permit. It is absent from the new permit's holds, and the new permit starts
    at 0 spent, so the same 5000 must not be spendable twice. Reconcile's get_account runs
    outside the capital lock, so the overlap is reachable."""
    async def go():
        ib, c = await _proven()                                    # permit: 10000
        orig, fired = ib.reqPositionsAsync, []

        async def positions_with_overlap():
            if not fired:
                fired.append(1)
                await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-mid"))
            return await orig()
        ib.reqPositionsAsync = positions_with_overlap
        await c.get_account()
        assert fired
        refused = await _buy_refused(c, qty=100, limit_price=50.0, client_order_id="sa-again")
        await c.aclose()
        return refused
    assert run(go()), "the second 5000 buy was accepted: 10000 + fees committed against 10000"


def _with_working_bag(lmt: float):
    """Turn a resting stock buy into a working BUY BAG (the bot always BUYs the BAG; a
    negative lmtPrice is a credit, combos.py). bag_contract sets no multiplier."""
    async def go(probe):
        ib, c = await _proven()
        await c.submit_order(req(qty=10, limit_price=1.0, client_order_id="sa-bag"))
        t = ib._trades[-1]
        t.contract = bag_contract("SPYX", [(101, 1, "BUY"), (102, 1, "SELL")])
        t.order.totalQuantity = 10
        t.orderStatus.remaining = 10
        t.order.lmtPrice = lmt
        await c.get_account()
        out = await probe(c)
        await c.aclose()
        return out
    return go


def test_a_working_debit_combo_is_reserved_at_the_option_multiplier():
    """10 spreads at a 2.00 debit commit 2000 of the 10000, so a 9000 stock buy must be
    refused. Today the BAG has no multiplier and is held at about 21."""
    async def probe(c):
        return await _buy_refused(c, qty=90, limit_price=100.0, client_order_id="sa-big")
    assert run(_with_working_bag(2.00)(probe))


def test_a_working_credit_combo_does_not_void_every_stock_permit():
    """A 1-unit credit combo (lmtPrice -1.00) is bounded. A small stock buy must still be
    possible; today lmt <= 0 counts as unbounded and no permit is issued."""
    async def probe(c):
        return c.session.permit is not None and not await _buy_refused(
            c, qty=10, limit_price=50.0, client_order_id="sa-small")
    assert run(_with_working_bag(-1.00)(probe))
