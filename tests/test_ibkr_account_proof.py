"""Entry proof from request-scoped account reads (risk BLOCKs on 8531998).

1. Every permissive account input comes from THIS refresh's own requests; a stale
   stream row can never enable a buy, and the bundle is timed by its oldest input.
2. A failed, timed-out, cancelled or incomplete refresh latches an entry-only block in
   the session; exits, stops and own cancels still pass; only a verified refresh clears it.
5. Rows are captured per reqId: a late row from an earlier (timed-out or cancelled)
   request, a row after the request's own end, or a row for another live request is
   never credited to this refresh.
Synthetic ids and round numbers only.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import session as session_mod
from tests.ibkr_mini_fake import AccountValue, Position, proven_rows
from tests.test_ibkr_equity import LIVE, _gateway_marker, make, req, run, stock  # noqa: F401 - fixture

D = Decimal


def _with(rows, *, drop=(), **tags):
    out = [r for r in rows if r.tag not in tags and r.tag not in drop]
    return out + [AccountValue(LIVE, t, v, "USD") for t, v in tags.items()]


def _sell():
    return req(side="sell", qty=1, position_intent="sell_to_close", client_order_id="sa-exit-1")


async def _connected(**kw):
    ib, c = make(**kw)
    ib.positions = [Position(LIVE, stock(), 2, 40.0)]
    assert await c.connect()
    return ib, c


def _funds(account, now):
    p = account.margin_capacity.project(now, borrowing=False, flat=True)
    return None if p is None else p.stock_funds


# ------------------------------------------------------------------ 1. permissive inputs


def test_summary_without_settled_cash_never_borrows_a_stale_stream_value():
    """Risk's case: the fresh summary omits SettledCash, the stream still holds 10000 from
    connect, cash totals agree, and 360 s later the old code still granted 10000."""
    async def go():
        ib, c = await _connected()
        fresh = [r for r in proven_rows(LIVE) if r.tag != "SettledCash"]
        ib.summary_values = ib.multi_values = fresh   # the stream (ib.values) keeps SettledCash 10000
        ib.now += timedelta(seconds=360)
        account = await c.get_account()
        assert ("SettledCash", "USD") not in {(r.tag, r.currency) for r in c._account_rows}
        assert _funds(account, ib.now) is None          # no settled-cash proof: no stock funds
        await c.aclose()
    run(go())


def test_required_permissive_field_missing_from_this_refresh_refuses_entries():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        await c.submit_order(req())
        ib.summary_values = [r for r in proven_rows(LIVE) if r.tag != "LookAheadAvailableFunds"]
        account = await c.get_account()
        assert not account.margin_capacity.ready      # reporting only
        assert "LookAheadAvailableFunds USD" in c.session.entry_blocks["account_proof"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req(client_order_id="sa-2"))
        await c.aclose()
    run(go())


@pytest.mark.parametrize("change", [
    {"drop": ("AccountReady",)}, {"AccountReady": "false"}, {"drop": ("TradingType-S",)},
    {"TradingType-S": "unknownmargin"}, {"drop": ("CashBalance",)},
])
def test_readiness_regime_and_usd_wallet_must_be_proven_by_this_refresh(change):
    async def go():
        ib, c = await _connected()
        rows = proven_rows(LIVE)
        drop = change.get("drop", ())
        scal = {k: v for k, v in change.items() if k != "drop"}
        rows = [r for r in rows if r.tag not in drop and r.tag not in scal]
        rows += [AccountValue(LIVE, t, v, "") for t, v in scal.items()]
        ib.summary_values = ib.multi_values = rows
        await c.get_account()
        assert "account_proof" in c.session.entry_blocks
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        await c.aclose()
    run(go())


def test_regime_change_on_the_same_connection_is_refused():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert "account_proof" not in c.session.entry_blocks
        rows = [r for r in proven_rows(LIVE) if r.tag != "TradingType-S"]
        ib.multi_values = rows + [AccountValue(LIVE, "TradingType-S", "regt", "")]
        await c.get_account()
        assert "TradingType-S changed" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_contradictory_duplicate_rows_in_one_request_are_refused():
    async def go():
        ib, c = await _connected()
        ib.after = lambda kind, rid: kind == "summary" and ib.wrapper.accountSummary(
            rid, LIVE, "NetLiquidation", "20000", "USD")
        await c.get_account()
        assert "contradictory" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_bundle_is_timed_by_its_oldest_input_not_by_the_gateway_reply():
    async def go():
        ib, c = await _connected()
        sent = ib.now
        ib.gateway_clock_offset = timedelta(seconds=3)   # in bounds, gateway ahead
        account = await c.get_account()
        assert account.margin_capacity.at == sent
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 2. entry breaker


def test_summary_timeout_latches_an_entry_only_block_that_exits_pass():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        ib.summary_answers = False
        with pytest.raises(BrokerError):
            await c.get_account()
        with pytest.raises(BrokerError, match="paused"):
            c.session.require_write("submit")                     # direct BUY via the session
        assert c.session.require_write("submit", risk_reducing=True) == c.session.connection_generation
        async def held(symbol):
            return 2.0                                            # the bot's journal: 2 own shares
        c.own_held_qty = held
        sell = await c.submit_order(_sell())                      # SELL for a held position goes
        assert sell.client_order_id == "sa-exit-1"
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        ib.summary_answers = True
        await c.get_account()                                     # only a verified refresh clears it
        await c.submit_order(req(client_order_id="sa-3"))
        await c.aclose()
    run(go())


def test_account_updates_snapshot_timeout_latches_too():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        ib.multi_answers = False
        with pytest.raises(BrokerError):
            await c.get_account()
        assert "account_proof" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_mapping_failure_and_cancellation_latch():
    async def go():
        ib, c = await _connected()
        await c.get_account()

        def bad(rows, **kw):
            raise ValueError("synthetic mapper failure")
        c._account_mapper = bad
        with pytest.raises(ValueError):
            await c.get_account()
        assert "account_proof" in c.session.entry_blocks
        c._account_mapper = None
        await c.get_account()
        assert "account_proof" not in c.session.entry_blocks
        ib.summary_answers = False
        task = asyncio.ensure_future(c.get_account())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "account_proof" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_no_entry_before_the_first_proof_after_expiry_or_on_a_new_connection():
    async def go():
        ib, c = await _connected()
        with pytest.raises(BrokerError, match="not proven"):
            await c.submit_order(req())                           # cold start
        await c.get_account()
        real, skip = c.session._mono, [0.0]
        c.session._mono = lambda: real() + skip[0]
        skip[0] = getattr(session_mod, "ACCOUNT_PROOF_TTL_S", 210.0) + 1                         # the proof ages past its TTL
        with pytest.raises(BrokerError, match="older than"):
            c.session.require_write("submit")
        await c.get_account()
        c.session.require_write("submit")
        ib.disconnect()
        await c.connect()                                         # new generation
        with pytest.raises(BrokerError, match="not proven"):
            c.session.require_write("submit")
        c.session.require_write("submit", risk_reducing=True)
        await c.get_account()
        c.session.require_write("submit")
        await c.aclose()
    run(go())


def test_clock_out_of_bounds_does_not_prove_and_alerts_once():
    async def go():
        ib, c = await _connected()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        ib.gateway_clock_offset = timedelta(seconds=600)
        await c.get_account()
        assert c.session.account_proof is None
        assert [a[3] for a in alerts] == ["ibkr:clock_skew"]
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ 5. request-scoped rows


def test_late_row_from_a_timed_out_request_is_never_credited_to_a_later_refresh():
    async def go():
        ib, c = await _connected()
        ib.summary_answers = False
        with pytest.raises(BrokerError):
            await c.get_account()                                 # request A times out
        old = ib.summary_ids[-1]
        ib.summary_answers = True
        late = lambda kind, rid: kind == "summary" and ib.wrapper.accountSummary(  # noqa: E731
            old, LIVE, "NetLiquidation", "99999", "USD")
        ib.before = ib.after = late                               # A's rows arrive inside B
        account = await c.get_account()
        assert account.equity == 10000
        assert "account_proof" not in c.session.entry_blocks      # B proved with B's rows only
        assert c._rows.discarded >= 2
        await c.aclose()
    run(go())


def test_rows_after_the_request_end_are_discarded():
    async def go():
        ib, c = await _connected()
        ib.after_end = lambda kind, rid: kind == "summary" and ib.wrapper.accountSummary(
            rid, LIVE, "NetLiquidation", "99999", "USD")
        account = await c.get_account()
        assert account.equity == 10000
        assert "account_proof" not in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_rows_of_another_live_summary_request_are_not_ours():
    async def go():
        ib, c = await _connected()
        other = ib.client.getReqId()                              # e.g. a CLI's accountSummaryAsync
        ib.before = ib.after = lambda kind, rid: ib.wrapper.accountSummary(
            other, LIVE, "TotalCashValue", "1", "USD")
        account = await c.get_account()
        assert (account.equity, account.cash) == (10000, 10000)
        await c.aclose()
    run(go())


def test_timed_out_then_successful_refresh_uses_only_its_own_rows():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        ib.multi_answers = False                                  # snapshot request times out
        with pytest.raises(BrokerError):
            await c.get_account()
        assert "account_proof" in c.session.entry_blocks
        stale_id = ib._req_id
        ib.multi_answers = True
        ib.before = lambda kind, rid: kind == "multi" and ib.wrapper.accountUpdateMulti(
            stale_id, LIVE, "", "AccountReady", "false", "")
        ib.after_end = lambda kind, rid: kind == "multi" and ib.wrapper.accountUpdateMulti(
            stale_id, LIVE, "", "AccountReady", "false", "")
        await c.get_account()
        assert "account_proof" not in c.session.entry_blocks
        await c.submit_order(req())
        await c.aclose()
    run(go())
