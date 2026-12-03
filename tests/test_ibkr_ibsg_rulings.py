"""F1, F2 and F4 against the IBSG gateway profile (C4.1/C4.2.1 shape, synthetic values).

The account answers with no SettledCash, the "$LEDGER-" family in exactly USD and BASE,
bare SettledCashByDate(-S) in USD and BASE, and only 180 s heartbeats while flat."""

from __future__ import annotations

from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from tests.ibkr_ibsg_fake import make_ibsg
from tests.test_ibkr_equity import _MARKER, _gateway_marker, req, run  # noqa: F401 - fixture


async def _refreshed(act=None):
    ib, c = make_ibsg(marker=_MARKER["path"])
    assert await c.connect()
    await c.get_account()
    if act is not None:
        act(ib)
        try:
            await c.get_account()
        except BrokerError:
            pass                                       # e.g. 1100 refuses the read itself
    return ib, c


async def _buy_ok(c) -> bool:
    try:
        await c.submit_order(req(qty=10, limit_price=50.0, client_order_id="sa-ibsg"))
    except BrokerError:
        return False
    return True


def test_clean_ibsg_account_gets_a_permit_without_settled_cash():
    """F1 without SettledCash: 0.98 x NetLiq - GPV caps the permit (10000 flat -> 9800)."""
    async def go():
        ib, c = await _refreshed()
        assert c.session.permit is not None and c.session.permit.funds == Decimal("9800")
        assert await _buy_ok(c)
        await c.aclose()
    run(go())


def test_heartbeats_keep_a_silent_flat_account_live():
    async def go():
        ib, c = await _refreshed(lambda ib: ib.advance(420, heartbeats=True))
        assert c.session.permit is not None and await _buy_ok(c)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("name,act", [
    ("ledger_eur", lambda ib: ib.push_ledger("EUR", value="100")),
    ("settled_by_date_eur", lambda ib: ib.push_settled_by_date("EUR", value="100")),
    ("no_heartbeat_241s", lambda ib: ib.advance(241)),
    ("connectivity_1100", lambda ib: ib.connectivity(1100)),
    ("account_ready_false", lambda ib: ib.push("AccountReady", "false")),
])
def test_vetoes_pause_entries(name, act):
    """F2: another currency in either family vetoes. F4: no heartbeat within 240 s, 1100,
    or a later AccountReady=false means no entries."""
    async def go():
        ib, c = await _refreshed(act)
        refused = not await _buy_ok(c)
        await c.aclose()
        return refused
    assert run(go()), name
