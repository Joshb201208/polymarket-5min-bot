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


def _sticky(c, ref="sa-exit-29"):
    """W9a: the durable sticky conflict in the sell evidence latch (term_min -1)."""
    latch = c.orders.sell_cum_latch(ref)
    return latch is not None and latch["term_min"] is not None and latch["term_min"] < 0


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
            assert _sticky(c)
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
            assert _sticky(c) and "remaining 5" in c._proof_note["sa-exit-29"]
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
            assert _sticky(c)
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
            assert not _sticky(c)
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


def _reserve(c, s, *, qty=29, perm=None, oid=None, symbol="SPYX"):
    """The durable send record + sell reservation a bot stop has (ids as IBKR assigned)."""
    ref = s.order.orderRef
    c.orders.record_send(ref, client_id=c.settings.client_id, qty=float(qty),
                         submitted_at=datetime(2026, 11, 24, 15, tzinfo=timezone.utc),
                         sell=(symbol, D(qty), SPYX_CON), symbol=symbol, con_id=SPYX_CON)
    c.orders.record_ids(ref, order_id=oid or s.order.orderId, perm_id=perm or s.order.permId)


def _raw(ib, s, status="Submitted", filled=0.0, remaining=29.0):
    ib.wrapper.orderStatus(s.order.orderId, status, filled, remaining, 0.0, s.order.permId, 0, 0.0,
                           s.order.clientId, "", 0.0)


@pytest.mark.parametrize("case", ["inactive", "pending_cancel", "blank_account", "no_raw", "not_own_ref",
                                  "zero_stop_price", "local_cancel", "other_durable_ids", "raw_filled_missing",
                                  "raw_remaining_missing", "raw_remaining_wrong", "reserved_qty_differs",
                                  "reserved_symbol_differs", "no_send_record"])
def test_w9b_only_a_positively_proven_own_working_stop_counts(case):
    """Risk repro on 214a7be: a Submitted stop with the same ref/account/conId/client but other
    orderId/permId than the durable record, raw filled and remaining None, counted as cover."""
    async def go():
        ib, c, _t = await _sell_29()
        try:
            kw = {"inactive": dict(status="Inactive"), "pending_cancel": dict(status="PendingCancel"),
                  "blank_account": dict(account=""), "no_raw": dict(raw=False),
                  "zero_stop_price": dict(aux=0.0)}.get(case, {})
            s = _stop(ib, c, **kw)
            if case == "other_durable_ids":
                _reserve(c, s, perm=s.order.permId + 7, oid=s.order.orderId + 7)
            elif case == "reserved_qty_differs":
                _reserve(c, s, qty=30)
            elif case == "reserved_symbol_differs":
                _reserve(c, s, symbol="OTHR")
            elif case not in ("not_own_ref", "no_send_record"):
                _reserve(c, s)
            if case == "no_send_record":
                c.orders.record_send("sa-stop-0001", client_id=c.settings.client_id, qty=29.0,
                                     submitted_at=datetime(2026, 11, 24, 15, tzinfo=timezone.utc),
                                     sell=("SPYX", D(29), SPYX_CON), symbol="SPYX", con_id=SPYX_CON)
            if case == "local_cancel":               # ib_async's local overwrite after an error
                s.orderStatus.status = "Cancelled"
            elif case == "raw_filled_missing":
                _raw(ib, s, filled=None)
            elif case == "raw_remaining_missing":
                _raw(ib, s, remaining=None)
            elif case == "raw_remaining_wrong":
                _raw(ib, s, remaining=20.0)
            assert c._working_stop(s, SPYX_CON, c.orders.open_sell_intents()) is None
            good = _stop(ib, c, ref="sa-stop-0002")
            good.order.permId = good.orderStatus.permId = s.order.permId + 50
            good.order.orderId = good.orderStatus.orderId = 950
            ib.status(good, "Submitted", filled=0)
            _reserve(c, good)
            assert c._working_stop(good, SPYX_CON, c.orders.open_sell_intents()) == 29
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
            _reserve(c, s)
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


# ============================================== W9a at ingest: durable before any proof runs

def test_w9a_raw_filled_0_then_cancelled_0_is_latched_at_ingest_and_no_replacement_sell_is_sent():
    """Risk repro on f586c0c: an exact SELL's raw Filled/0 followed at once by Cancelled/0,
    before any proof ran: the reservation was released and a replacement SELL was sent."""
    async def go():
        ib, c, t = await _sell_29()
        try:
            ib.status(t, "Filled", filled=0)
            assert _sticky(c)                           # latched in the callback itself
            ib.status(t, "Cancelled", filled=0)
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-exit-next"))
            assert len(ib.placed) == 1 and "sa-exit-29" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
    run(go())


def test_w9a_a_completed_row_above_the_requested_quantity_is_latched_at_ingest():
    async def go():
        ib, c, t = await _sell_29()
        try:
            async def completed(api_only):
                return [_completed(t, "Cancelled", 30)]
            ib.reqCompletedOrdersAsync = completed
            c._raw.clear()
            assert await c._load_completed()
            assert _sticky(c)
        finally:
            await c.aclose()
    run(go())


async def _durable_sell_29(tmp_path):
    from tests.test_ibkr_entry_fence import _client
    ib, c = await _client(tmp_path, stage=1, lot=29)
    await c.submit_order(_exit(qty=29, cid="sa-exit-29"))
    return ib, c, ib._trades[-1]


def test_w9a_the_invalid_shape_survives_a_restart(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    async def go():
        ib, c, t = await _durable_sell_29(tmp_path)
        ib.status(t, "Filled", filled=0)
        await c.aclose()
        s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
        assert s2.sell_cum_latch("sa-exit-29")["term_min"] == -1
        assert "sa-exit-29" in s2.open_sell_intents()
    run(go())


def test_w9a_a_failed_evidence_write_holds_and_is_replayed_after_a_restart(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    async def go():
        ib, c, t = await _durable_sell_29(tmp_path)
        alerts = _alerts(c)
        real = c.orders._latch_tx

        def boom(**kw):
            raise OSError("disk")
        c.orders._latch_tx = boom
        ib.status(t, "Filled", filled=0)
        assert c._latch_held()
        assert [a for a in alerts if a[0] == "critical" and "sell evidence not saved" in a[1]]
        ib.status(t, "Cancelled", filled=0)
        with pytest.raises(BrokerError):
            await c.submit_order(_exit(29, "sa-exit-next"))
        assert len(ib.placed) == 1
        c.orders._latch_tx = real
        await c.aclose()
        s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
        assert s2.pending_latches() >= 1            # the fsynced write-ahead record is still there
        assert s2.replay_latches() == 0
        assert s2.sell_cum_latch("sa-exit-29")["term_min"] == -1 and "sa-exit-29" in s2.open_sell_intents()
    run(go())
