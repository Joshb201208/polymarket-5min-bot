"""W9a / W9b / W9c (risk repros on 70b3235): a terminal record must match the exact
durable requested quantity (an invalid shape is a sticky unsafe observation); stop
coverage needs positive, fresh, exact proof; completed-orders proof comes only from the
latest successful response. Synthetic data only: U0000001, round numbers, 0000 ids."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from tests.ibkr_mini_fake import OrderStatus, Trade
from tests.test_ibkr_entry_fence import SPYX_CON, _alerts, _exit, _sell_29
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, run  # noqa: F401
from tests.test_ibkr_w8_followups import _sell_fill

D = Decimal


def _completed(t, status, n):
    """ib_async's completed-orders shape: Order.filledQuantity is the cumulative."""
    o = copy.copy(t.order)
    o.filledQuantity = float(n)
    return Trade(t.contract, o, OrderStatus(orderId=o.orderId, status=status, permId=o.permId), [], [])


def _held(alerts):
    return [a for a in alerts if a[0] == "critical" and "own SELL held" in a[1]]


# ================================================================== W9a: terminal shape

@pytest.mark.parametrize("status,filled,fill_execs", [
    ("Filled", 0, 0),          # risk repro: raw Filled, cumulative 0, no executions, 29 held
    ("Filled", 10, 10),        # Filled for less than the 29 requested
    ("Cancelled", 30, 0)])     # a cumulative above the requested quantity
def test_w9a_an_invalid_raw_terminal_shape_holds_and_stays_unsafe(status, filled, fill_execs):
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            if fill_execs:
                _sell_fill(ib, t, fill_execs)
            ib.status(t, status, filled=filled)
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-next"))
            assert len(ib.placed) == 1 and "sa-exit-29" in c.orders.open_sell_intents()
            [held] = _held(alerts)
            assert "invalid terminal record" in held[2]
            assert "invalid terminal record" in c.orders.get_state("sell-unsafe:sa-exit-29")
            ib.status(t, "Cancelled", filled=0)            # a later clean-looking record: still held
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-next2"))
            assert len(ib.placed) == 1
        finally:
            await c.aclose()
    run(go())


def test_w9a_raw_filled_with_a_remaining_quantity_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _sell_fill(ib, t, 29)
            ib.wrapper.orderStatus(t.order.orderId, "Filled", 29.0, 5.0, 40.0, t.order.permId, 0, 0.0,
                                   t.order.clientId, "", 0.0)
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
            assert "remaining 5" in c.orders.get_state("sell-unsafe:sa-exit-29")
        finally:
            await c.aclose()
    run(go())


def test_w9a_a_completed_filled_row_short_of_the_requested_quantity_is_not_proof():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _sell_fill(ib, t, 10)

            async def completed(api_only):
                return [_completed(t, "Filled", 10)]
            ib.reqCompletedOrdersAsync = completed
            c._raw.clear()
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
            assert c.orders.get_state("sell-unsafe:sa-exit-29")
        finally:
            await c.aclose()
    run(go())


def test_w9a_the_exact_fill_still_releases():
    async def go():
        ib, c, t = await _sell_29()
        try:
            _sell_fill(ib, t, 29)
            ib.status(t, "Filled", filled=29)
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is not None
            assert c.orders.get_state("sell-unsafe:sa-exit-29") is None
        finally:
            await c.aclose()
    run(go())


# ================================================================== W9b: stop coverage

def _stop(ib, c, *, status="Submitted", account=LIVE, raw=True, ref="sa-stop-0001", qty=29, aux=35.0):
    t = ib.add_foreign(symbol="SPYX", action="SELL", qty=qty, aux=aux, client_id=c.settings.client_id,
                       order_id=900, ref=ref)
    t.contract.conId = SPYX_CON
    t.order.account = account
    if raw:
        ib.status(t, status, filled=0)
    else:
        t.orderStatus.status = status
    return t


@pytest.mark.parametrize("case", ["inactive", "pending_cancel", "blank_account", "no_raw", "not_own_ref",
                                  "zero_stop_price", "local_cancel"])
def test_w9b_only_a_positively_proven_own_working_stop_counts(case):
    async def go():
        ib, c, _t = await _sell_29()
        try:
            kw = {"inactive": dict(status="Inactive"), "pending_cancel": dict(status="PendingCancel"),
                  "blank_account": dict(account=""), "no_raw": dict(raw=False),
                  "zero_stop_price": dict(aux=0.0)}.get(case, {})
            s = _stop(ib, c, **kw)
            if case == "local_cancel":               # ib_async's local overwrite after an error
                s.orderStatus.status = "Cancelled"
            own = {"sa-stop-0001"} if case != "not_own_ref" else set()
            assert c._working_stop(s, SPYX_CON, own) is None
            good = _stop(ib, c, ref="sa-stop-0002")
            good.order.permId = good.orderStatus.permId = s.order.permId + 50
            ib.status(good, "Submitted", filled=0)
            assert c._working_stop(good, SPYX_CON, {"sa-stop-0002"}) == 29
        finally:
            await c.aclose()
    run(go())


def test_w9b_an_inactive_stop_makes_the_held_sell_alert_say_uncovered_or_unverified():
    """Risk repro: an Inactive GTC stop for exactly the 29 was reported as coverage."""
    async def go():
        ib, c, t = await _sell_29()
        alerts = _alerts(c)
        try:
            s = _stop(ib, c, status="Inactive")
            c.orders.record_send("sa-stop-0001", client_id=c.settings.client_id, qty=29.0,
                                 submitted_at=datetime(2026, 11, 24, 15, tzinfo=timezone.utc),
                                 sell=("SPYX", D(29), SPYX_CON), symbol="SPYX", con_id=SPYX_CON)
            c._hold_sell("SPYX", SPYX_CON, ["sa-exit-29"], ["test"], [s], 29.0)
            [held] = _held(alerts)
            assert "UNCOVERED OR UNVERIFIED EXPOSURE" in held[2] and "covers the 29" not in held[2]
            ib.status(s, "Submitted", filled=0)
            c.session.unblock_entries(f"sell-held:{SPYX_CON}")
            c._hold_sell("SPYX", SPYX_CON, ["sa-exit-29"], ["test"], [s], 29.0)
            assert "broker-confirmed working GTC stop of the bot covers the 29" in _held(alerts)[-1][2]
        finally:
            await c.aclose()
    run(go())


# ================================================================== W9c: completed freshness

@pytest.mark.parametrize("second", ["empty", "timeout"])
def test_w9c_a_row_from_an_earlier_completed_response_is_never_proof(second):
    """Risk repro: C0 (completed Cancelled/0), then a successful EMPTY latest response (or
    a failed one), raw cleared: the earlier row still released and a second SELL 29 went."""
    async def go():
        ib, c, t = await _sell_29()
        try:
            async def c0(api_only):
                return [_completed(t, "Cancelled", 0)]
            ib.reqCompletedOrdersAsync = c0
            c._raw.clear()
            assert await c._load_completed()
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is not None    # sanity: exact C0

            async def latest(api_only):
                if second == "timeout":
                    raise TimeoutError
                return []
            ib.reqCompletedOrdersAsync = latest
            assert await c._load_completed() is (second == "empty")
            assert c._terminal_proof("sa-exit-29", SPYX_CON, set()) is None
            c._completed_at = None
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-next"))
            assert len(ib.placed) == 1
        finally:
            await c.aclose()
    run(go())
