"""Risk ruling (a), 3 Dec 2026: an own SELL whose terminal status changes at the SAME
cumulative (Filled/29 then Cancelled/29) is released only when both statuses are exact
and individually valid AND the current executions (journal) and a fresh positions read
agree; anything else stays held. Synthetic data only."""

from __future__ import annotations

from stock_agent.ibkr.client import _PROVEN_TERMINAL
from tests.test_ibkr_entry_fence import _alerts, _sell_29
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401
from tests.test_ibkr_w8_followups import _sell_fill


def _flip(ib, t, *, journal=True, flat=True):
    if journal:
        _sell_fill(ib, t, 29)
    ib.status(t, "Filled", filled=29)
    ib.status(t, "Cancelled", filled=29)                 # same cumulative, other terminal
    ib.positions = [] if flat else ib.positions


def test_filled_then_cancelled_at_the_same_cumulative_releases_when_everything_agrees():
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            assert {"Filled", "Cancelled"} <= set(_PROVEN_TERMINAL)
            _flip(ib, t)
            await c._settle_all()
            assert "sa-exit-29" not in c.orders.open_sell_intents()
            assert not any(a[0] == "critical" for a in alerts)
        finally:
            await c.aclose()
    run(go())


def test_the_same_flip_without_journaled_executions_stays_held():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _flip(ib, t, journal=False)
            await c._settle_all()
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def test_the_same_flip_with_positions_that_disagree_stays_held():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _flip(ib, t, flat=False)                      # IBKR still shows the 29 shares
            await c._settle_all()
            assert "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())
