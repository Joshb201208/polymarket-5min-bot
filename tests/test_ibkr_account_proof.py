"""Entry proof from request-scoped account reads (risk BLOCKs on 8531998).

1. Every permissive account input comes from THIS refresh's own requests; a stale
   stream row can never enable a buy, and the bundle is timed by its oldest input.
2. A failed, timed-out, cancelled or incomplete refresh latches an entry-only block in
   the session; exits, stops and own cancels still pass; only a verified refresh clears it.
A. AccountReady and TradingType-S (no summary tag) come only from the legacy stream
   ib_async opens in connectAsync, captured at the raw wrapper.updateAccountValue
   callback for the pinned account: this connection's accountDownloadEnd, explicit
   "true" in the initial batch, one recognised regime locked until reconnect, and an
   advancing updateAccountTime heartbeat within 240 s (lead ruling F4); false/invalid/
   regime change revokes synchronously until reconnect.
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
from stock_agent.ibkr.ib_types import Order
from tests.ibkr_mini_fake import AccountValue, Position, proven_rows
from tests.test_ibkr_equity import LIVE, _gateway_marker, make, own_lot, req, run, stock  # noqa: F401 - fixture

D = Decimal


def _with(rows, *, drop=(), **tags):
    out = [r for r in rows if r.tag not in tags and r.tag not in drop]
    return out + [AccountValue(LIVE, t, v, "USD") for t, v in tags.items()]


def _sell():
    return req(side="sell", qty=1, position_intent="sell_to_close", client_order_id="sa-exit-1")


async def _connected(prep=None, **kw):
    ib, c = make(**kw)
    if prep is not None:
        prep(ib)
    own_lot(c, ib, 2)                     # M1: 2 SPYX the bot bought (exits are real)
    assert await c.connect()
    return ib, c


def _funds(account, now):
    p = account.margin_capacity.project(now, borrowing=False, flat=True)
    return None if p is None else p.stock_funds


# ------------------------------------------------------------------ 1. permissive inputs


def test_summary_without_settled_cash_never_borrows_a_stale_stream_value():
    """Risk's case: the fresh summary omits SettledCash while the stream still holds 10000
    from connect. The funds come from this summary (F1: TotalCashValue and 0.98 x NetLiq -
    GrossPositionValue), never from the stale stream SettledCash."""
    async def go():
        ib, c = await _connected()
        fresh = [r for r in proven_rows(LIVE) if r.tag not in {"SettledCash", "SettledCashByDate"}]
        ib.summary_values = fresh                      # the stream (ib.values) keeps SettledCash 10000
        ib.now += timedelta(seconds=360)
        account = await c.get_account()
        assert ("SettledCash", "USD") not in {(r.tag, r.currency) for r in c._account_rows}
        assert account.margin_capacity.settled_cash is None     # the stream value is not used
        assert _funds(account, ib.now) == 9800                  # .98 x 10000 - 0 from the summary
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


def test_a_summary_amount_not_carried_as_usd_refuses_entries():
    """Lead addendum 2: every summary amount the permit uses must be explicitly USD; a
    BASE NetLiquidation is never read as USD."""
    async def go():
        ib, c = await _connected()
        rows = [r for r in proven_rows(LIVE) if r.tag != "GrossPositionValue"]
        ib.summary_values = rows + [AccountValue(LIVE, "GrossPositionValue", "0", "BASE")]
        await c.get_account()
        assert "GrossPositionValue USD" in c.session.entry_blocks["account_proof"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        await c.aclose()
    run(go())


@pytest.mark.parametrize("change", [
    {"drop": ("AccountReady",)}, {"AccountReady": "false"}, {"AccountReady": "1"},
    {"drop": ("TradingType-S",)}, {"TradingType-S": "unknownmargin"},
])
def test_readiness_and_regime_must_be_proven_by_this_connections_stream(change):
    def prep(ib):
        drop = change.get("drop", ())
        scal = {k: v for k, v in change.items() if k != "drop"}
        rows = [r for r in proven_rows(LIVE) if r.tag not in drop and r.tag not in scal]
        ib.stream_values = rows + [AccountValue(LIVE, t, v, "") for t, v in scal.items()]

    async def go():
        ib, c = await _connected(prep)
        await c.get_account()                                  # the summary itself is complete
        assert "account_proof" in c.session.entry_blocks
        # Risk (12-28): a missing/unknown live TradingType-S is a regime conflict: every
        # write held (not merely entries paused), own cancels too
        regime = "TradingType-S" in change.get("drop", ()) or "TradingType-S" in change
        with pytest.raises(BrokerError, match="every write held" if regime else "paused"):
            await c.submit_order(req())
        if regime:
            assert c._all_writes_latch is not None and "TradingType-S" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_summary_readiness_rows_never_stand_in_for_the_stream():
    def prep(ib):
        ib.stream_values = [r for r in proven_rows(LIVE) if r.tag != "AccountReady"]
        ib.summary_values = proven_rows(LIVE)                  # carries AccountReady true

    async def go():
        ib, c = await _connected(prep)
        await c.get_account()
        assert "AccountReady not true" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_regime_change_on_the_same_connection_revokes_until_reconnect():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert "account_proof" not in c.session.entry_blocks
        ib.push("TradingType-S", "regt")                       # mid-session regime change
        assert c.session.account_proof is None                 # revoked synchronously
        # Risk (12-28): an observed live regime drift latches EVERY write at once
        with pytest.raises(BrokerError, match="every write held"):
            await c.submit_order(req())
        held = c._all_writes_latch
        assert held is not None and "TradingType-S" in held
        ib.push("TradingType-S", "cash")
        await c.get_account()                                  # still locked: no new proof
        assert "TradingType-S" in c.session.entry_blocks["account_proof"]
        ib.disconnect()
        await c.connect()                                      # a reconnect never clears the latch
        await c.get_account()
        assert c._all_writes_latch == held                     # only the reviewed operator clear
        with pytest.raises(BrokerError, match="every write held"):
            await c.submit_order(req())
        assert not ib.placed if hasattr(ib, "placed") else True
        await c.aclose()
    run(go())


def test_account_ready_false_after_a_refresh_revokes_before_send():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        ib.push("AccountReady", "false")
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())                        # proven a moment ago: refused
        async def held(symbol, con=None):
            return 2.0
        c.own_held_qty = held
        await c.submit_order(_sell())                          # exits still go
        ib.push("AccountReady", "true")
        with pytest.raises(BrokerError, match="paused"):       # false -> true: no resurrection
            c.session.require_write("submit")
        await asyncio.sleep(0)                                 # R5: this socket is closed
        assert not ib.connected
        await c.connect()                                      # a new initial batch proves it
        await c.get_account()
        await c.submit_order(req())
        await c.aclose()
    run(go())


def test_account_ready_false_between_final_check_inputs_is_seen_at_write_time():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        gen = c.session.connection_generation
        c.session.require_write("submit")                                         # proven
        ib.push("AccountReady", "false")
        with pytest.raises(BrokerError, match="AccountReady"):
            c._final_admission(gen, "submit", cost=Decimal(100), order=Order(
                action="BUY", totalQuantity=1, lmtPrice=100, orderRef="sa-x"), symbol="SPYX")
        c._final_admission(gen, "submit", risk_reducing=True)
        await c.aclose()
    run(go())


def test_no_download_end_on_this_connection_means_no_proof():
    async def go():
        ib, c = await _connected(lambda ib: setattr(ib, "download_ends", False))
        await c.get_account()
        assert "account download not complete" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def test_previous_connections_download_does_not_count_after_reconnect():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        ib.disconnect()
        ib.download_ends = False
        await c.connect()
        await c.get_account()
        assert "account download not complete" in c.session.entry_blocks["account_proof"]
        await c.aclose()
    run(go())


def _skip(c):
    real, skip = c.session._mono, [0.0]
    c.session._mono = lambda: real() + skip[0]
    return skip


def test_flat_account_first_buy_after_more_than_210s_quiet_with_the_heartbeat():
    """Day one: connect flat, no value rows at all for > 210 s (C4.1 S16: a flat account
    sends none), then the first BUY. The 180 s updateAccountTime heartbeat keeps it live."""
    async def go():
        ib, c = await _connected()
        skip = _skip(c)
        for i in range(1, 4):                                  # 540 s of no trading
            skip[0] = 180.0 * i
            ib.now += timedelta(seconds=180)
            ib.heartbeat(f"15:{3 * i:02d}")
        await c.get_account()                                  # the bot's pre-trade refresh
        await c.submit_order(req())                            # the first buy goes
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_no_heartbeat_for_more_than_240s_fails_closed_and_alerts_once():
    async def go():
        ib, c = await _connected()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        skip = _skip(c)
        await c.get_account()
        skip[0] = 241.0
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("submit")
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("submit")
        # Risk ruling 28 Dec (option B, LIVE): 240 s stale refuses every write, exits too,
        # WITHOUT a latch and without the all-writes page (that comes at 420 s); the old
        # entries-only page ("exits and stops still attempted") would be false here
        assert c._all_writes_latch is None
        assert [a[3] for a in alerts if a[3] == "ibkr:all-writes-held"] == []
        assert not [a for a in alerts if "exits and stops still attempted" in str(a)]
        ib.push("AccruedCash", "1", "USD")                     # value rows do not renew liveness
        await c.get_account()                                  # nor does a fresh summary
        assert "heartbeat" in c.session.entry_blocks["account_proof"]
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("submit", risk_reducing=True)  # exits refused too (live)
        ib.heartbeat("15:04")                                  # a fresh proof on this connection
        await c.get_account()
        c.session.require_write("submit")                      # lifts the transient veto
        assert c._all_writes_latch is None
        await c.aclose()
    run(go())


def test_heartbeat_boundary_and_duplicate_minutes():
    """F4: 240 s is the boundary; a repeated minute (duplicate burst arrivals) or a minute
    running backwards does not renew; another account's rows never do."""
    async def go():
        ib, c = await _connected()
        skip = _skip(c)
        skip[0] = 239.5
        await c.get_account()
        assert "account_proof" not in c.session.entry_blocks   # inside 240 s: still live
        skip[0] = 200.0
        ib.heartbeat("15:00")                                  # the initial minute again
        ib.heartbeat("14:57")                                  # backwards
        ib.wrapper.updateAccountValue("AccruedCash", "1", "USD", "U0000009")   # not pinned
        ib.accountValueEvent.emit(AccountValue(LIVE, "AccruedCash", "1", "USD"))  # cache traffic
        skip[0] = 241.0
        await c.get_account()
        assert "heartbeat" in c.session.entry_blocks["account_proof"]
        assert c.stream.account_times == ["15:00", "15:00", "14:57"]
        assert c._all_writes_latch is None                     # 241 s: refused, not latched (option B)
        ib.heartbeat("15:03")
        await c.get_account()
        assert "account_proof" not in c.session.entry_blocks
        await c.aclose()
    run(go())


@pytest.mark.parametrize("code", [1100, 1101, 1102])
def test_upstream_loss_or_restore_resets_the_stream_and_restore_reconnects(code):
    """F4/R5: 1100/1101/1102 discard the earlier batch (readiness, regime, ledger,
    heartbeat). On restore there is no same-socket resubscribe: the socket is closed and
    only a new connection's initial batch proves the account again."""
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c.session.permit is not None
        resubscribed = []
        ib.client.reqAccountUpdates = lambda on, acct: resubscribed.append(on)
        ib.errorEvent.emit(-1, code, "connectivity", None)
        await asyncio.sleep(0)
        assert c.session.permit is None and resubscribed == []
        assert c.stream.reason() is not None and c.stream.currency_state() == "unknown"
        assert ib.connected is (code == 1100)                  # restore: socket closed
        if code != 1100:
            assert await c.connect()                           # a new connection's batch
            await c.get_account()
            assert c.stream.reason() is None and c.session.permit is not None
        await c.aclose()
    run(go())


def test_account_ready_back_to_true_on_the_same_connection_reconnects():
    """R5: readiness loss is not cleared by a later "true" on the same socket."""
    async def go():
        ib, c = await _connected()
        await c.get_account()
        ib.wrapper.updateAccountValue("AccountReady", "false", "", LIVE)
        assert c.session.permit is None
        ib.wrapper.updateAccountValue("AccountReady", "true", "", LIVE)
        await asyncio.sleep(0)
        assert c.stream.reason() is not None and not ib.connected
        assert await c.connect()
        await c.get_account()
        assert c.session.permit is not None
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
        async def held(symbol, con=None):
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
            c.session.require_write("submit")                     # cold start
        await c.get_account()
        real, skip = c.session._mono, [0.0]
        c.session._mono = lambda: real() + skip[0]
        skip[0] = getattr(session_mod, "ACCOUNT_PROOF_TTL_S", 210.0) + 1                         # the proof ages past its TTL
        ib.heartbeat("15:03")                                     # the stream itself is live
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
        ib.summary_answers = False                                # request A times out
        with pytest.raises(BrokerError):
            await c.get_account()
        assert "account_proof" in c.session.entry_blocks
        stale_id = ib.summary_ids[-1]
        ib.summary_answers = True
        stale = lambda kind, rid: ib.wrapper.accountSummary(      # noqa: E731
            stale_id, LIVE, "CashBalance", "99999", "USD")
        ib.before = ib.after_end = stale                          # A's rows around B
        account = await c.get_account()
        assert account.cash == 10000
        assert "account_proof" not in c.session.entry_blocks
        await c.submit_order(req())
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ settled cash (lead ruling)


def test_missing_settled_cash_is_not_an_alert_and_still_proves_the_account():
    """F1: IBSG never sends SettledCash; the permit comes from the summary's other
    amounts, so its absence is the normal case, not a critical page on every refresh."""
    async def go():
        ib, c = await _connected()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        ib.summary_values = [r for r in proven_rows(LIVE) if r.tag != "SettledCash"]
        await c.get_account()
        await c.get_account()
        assert alerts == []
        assert c.session.account_proof_reason() is None
        await c.aclose()
    run(go())
