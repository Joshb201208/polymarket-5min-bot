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
from tests.test_ibkr_equity import LIVE, _gateway_marker, a_minute_later, make, own_lot, req, run, stock  # noqa: F401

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
        a_minute_later(ib, c)                                 # R13: a newer connect beat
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


def _skip(c, ib=None):
    """Skip the session's monotonic clock; with ``ib``, the fake's wall clock (ib.now) moves
    with it (R14: the beat clock refuses a wall step that monotonic time did not make)."""
    real = c.session._mono
    skip = _Skip(ib)
    c.session._mono = lambda: real() + skip[0]
    return skip


class _Skip(list):
    def __init__(self, ib):
        super().__init__([0.0])
        self._ib, self._t0 = ib, None if ib is None else ib.now

    def __setitem__(self, i, v):
        super().__setitem__(i, v)
        if self._ib is not None:
            self._ib.now = self._t0 + timedelta(seconds=float(v))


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
        skip = _skip(c, ib)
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
        ib.heartbeat("15:04")                                  # a fresh proof (the wall moved with skip)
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
        skip = _skip(c, ib)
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
        ib.heartbeat("15:03")                                  # rule 4: the wall moved with skip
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
        a_minute_later(ib, c)                                 # R13: the reconnect's beat is newer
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
        a_minute_later(ib, c)                                 # R13: a newer connect beat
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
        skip = _skip(c, ib)                                       # R14: the wall moves with it
        skip[0] = getattr(session_mod, "ACCOUNT_PROOF_TTL_S", 210.0) + 1                         # the proof ages past its TTL
        ib.heartbeat("15:03")                                     # the stream itself is live
        with pytest.raises(BrokerError, match="older than"):
            c.session.require_write("submit")
        await c.get_account()
        c.session.require_write("submit")
        ib.disconnect()
        a_minute_later(ib, c)                                    # R13: a newer connect beat
        await c.connect()                                         # new generation
        with pytest.raises(BrokerError, match="not proven"):
            c.session.require_write("submit")
        c.session.require_write("submit", risk_reducing=True)
        assert c.stream._beat_at is None                          # R13: cached 15:03 was credited
        ib.heartbeat(ib.now.strftime("%H:%M"))                    # R16: <30 s after the cached
        await c.get_account()                                     # beat: ignored, credit kept
        with pytest.raises(BrokerError, match="not proven"):
            c.session.require_write("submit")
        a_minute_later(ib, c)
        ib.heartbeat(ib.now.strftime("%H:%M"))                    # the next genuine tick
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


# ------------------------------------------------------------------ rule 4: heartbeat plausibility


class _Clk:
    """Monotonic seconds and the proven wall clock (UTC), moved together; ``ok`` False = no
    clock proof on this transport (or a clock block)."""

    def __init__(self, wall):
        from datetime import datetime, timezone
        self.m, self.wall, self.ok = 0.0, datetime(*wall, tzinfo=timezone.utc), True

    def step(self, s):
        self.m += s
        self.wall += timedelta(seconds=s)


def _hm(at):
    """A beat instant (UTC since R14) as its New York "HH:MM"."""
    from zoneinfo import ZoneInfo
    return at.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")


def _sp(clk):
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr.account_proof import StreamProof
    return StreamProof(lambda: LIVE, lambda: clk.m, 60.0, lambda *a: None,
                       proven_now=lambda: clk.wall if clk.ok else None, beat_tz=ZoneInfo("America/New_York"))


def test_rule4_the_measured_connect_sequence():
    """hb_probe: 04:34 at connect (04:36:44 New York), 03:19 x6 and 00:40 x4 at 0.5 s, 04:37
    at 16 s, then +3 min every 180 s. The burst never renews; the 16 s tick is inside the
    30 s gap (no credit, the anchor stays 04:34); the 196 s tick counts."""
    clk = _Clk((2026, 12, 29, 9, 36, 44))
    sp = _sp(clk)
    sp.on_time("04:34")
    assert sp._beat_at == 0.0                                 # the socket's one arrival credit
    clk.step(0.5)
    for stamp in ["03:19"] * 6 + ["00:40"] * 4:               # -75 / -234 min: implausible
        sp.on_time(stamp)
    assert sp._beat_at == 0.0 and _hm(sp._beat_ref) == "04:34"
    clk.step(15.5)
    for _ in range(6):
        sp.on_time("04:37")                                   # genuine, but 16 s after the anchor
    assert sp._beat_at == 0.0 and _hm(sp._beat_ref) == "04:34"
    clk.step(180.0)
    sp.on_time("04:40")
    assert sp._beat_at == clk.m == 196.0                      # d 6, e 3.27: counts
    for _ in range(5):
        sp.on_time("04:40")                                   # the rest of its burst
    assert sp._beat_at == 196.0
    clk.step(180.0)
    sp.on_time("04:43")
    assert sp._beat_at == 376.0
    clk.step(9 * 60.0 + 30)                                   # a later summary at 04:52:30
    for stamp in ("03:19", "00:40"):                          # -93 / -252 min: implausible
        sp.on_time(stamp)
    assert sp._beat_at == 376.0 and _hm(sp._beat_ref) == "04:43"


def test_rule4_a_same_burst_forward_pair_promotes_once():
    clk = _Clk((2027, 1, 5, 9, 34, 30))
    sp = _sp(clk)
    sp.on_time("04:34")
    clk.step(40.0)
    sp.on_time("04:35")                                       # d 1, e 0.67: counts
    sp.on_time("04:36")                                       # same burst: inside the 30 s gap
    assert sp._beat_at == 40.0 and _hm(sp._beat_ref) == "04:35"


def test_rule4_a_stale_first_beat_gets_no_credit_no_anchor_then_ticks_recover():
    """Risk 30 Dec 2026 (real Gateway A r6): a stale first beat is neither credit, anchor
    nor high-water mark; it frees the slot and keeps the socket's one credit, and R16's
    30 s floor starts at its receipt. The 16 s tick is inside that floor (ignored); the
    196 s tick takes the waiting credit at its own receipt."""
    clk = _Clk((2026, 12, 29, 9, 36, 44))
    sp = _sp(clk)
    sp.on_time("00:40")                                       # hours old
    assert sp._beat_at is None and sp._beat_ref is None and sp._beat_hwm is None
    assert sp._beat_credit and sp._beat_pending is None and sp._beat_held_at == 0.0
    clk.step(16.0)
    sp.on_time("04:37")                                       # inside the floor: ignored
    assert sp._beat_at is None and sp._beat_ref is None and sp._beat_credit
    clk.step(180.0)
    sp.on_time("04:40")                                       # the waiting credit
    assert sp._beat_at == 196.0 and _hm(sp._beat_ref) == "04:40" and not sp._beat_credit


def test_rule4_the_first_beat_is_credited_only_after_the_clock_proof():
    clk = _Clk((2027, 1, 5, 9, 36, 44))
    clk.ok = False                                            # before the 3-sample seed
    sp = _sp(clk)
    clk.step(0.15)
    sp.on_time("04:34")
    assert sp._beat_at is None and sp._beat_ref is None       # provisional
    clk.step(2.2)
    sp.clock_proven()                                         # still no proof: still provisional
    assert sp._beat_at is None
    clk.ok = True
    sp.clock_proven()
    assert sp._beat_at == 0.15 and _hm(sp._beat_ref) == "04:34"   # from its arrival


def test_rule4_a_first_beat_stale_as_of_its_arrival_is_not_credited_after_the_proof():
    clk = _Clk((2027, 1, 5, 9, 36, 44))
    clk.ok = False
    sp = _sp(clk)
    sp.on_time("04:36")
    clk.step(600.0)                                           # proof only 10 min later
    clk.ok = True
    sp.clock_proven()                                         # judged as of its arrival: plausible
    assert sp._beat_at == 0.0
    clk2 = _Clk((2027, 1, 5, 9, 36, 44))
    clk2.ok = False
    sp2 = _sp(clk2)
    sp2.on_time("04:30")                                      # 6 min old at its arrival
    clk2.step(2.0)
    clk2.ok = True
    sp2.clock_proven()
    assert sp2._beat_at is None and sp2._beat_ref is None


def test_rule4_a_missed_tick_still_counts():
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    clk.step(360.0)
    sp.on_time("04:43")                                       # d 6, e 6
    assert sp._beat_at == 360.0


def test_rule4_a_replay_after_a_long_gap_never_counts():
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    clk.step(3 * 3600.0)                                      # no refresh for hours
    for stamp in ("04:37", "04:40", "07:20"):                 # cached ticks replayed
        sp.on_time(stamp)
    assert sp._beat_at == 0.0


def test_rule4_new_york_midnight_rollover_on_a_real_date():
    clk = _Clk((2027, 1, 5, 4, 59, 30))                       # 23:59:30 on 4 Jan in New York
    sp = _sp(clk)
    sp.on_time("23:58")
    assert sp._beat_at == 0.0
    clk.step(180.0)                                           # 00:02:30 on 5 Jan
    sp.on_time("00:01")                                       # d 3 across midnight
    assert sp._beat_at == 180.0 and sp._beat_ref.date().isoformat() == "2027-01-05"


def test_rule4_one_arrival_credit_per_socket():
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    assert sp._beat_at == 0.0
    clk.step(10.0)
    sp.reset(new_socket=False)                                # 1100 on the same socket
    sp.on_time("04:37")
    assert sp._beat_at is None                                # anchors only: no second credit
    clk.step(5.0)
    sp.reset()                                                # a new socket (on_connecting)
    sp.on_time("04:38")                                       # a newer minute: its arrival credit
    assert sp._beat_at == 15.0


def test_rule4_no_clock_proof_no_credit_and_no_count():
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    clk.ok = False                                            # a clock block lands
    clk.step(180.0)
    sp.on_time("04:40")
    assert sp._beat_at == 0.0
    clk2 = _Clk((2027, 1, 5, 9, 37, 5))
    clk2.ok = False
    sp2 = _sp(clk2)
    sp2.on_time("04:37")
    clk2.step(180.0)
    sp2.on_time("04:40")
    assert sp2._beat_at is None and sp2._beat_ref is None


def test_rule4_the_client_beat_clock_needs_a_live_clock_proof():
    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c._beat_clock() is not None
        c.session.entry_blocks["clock_skew"] = "synthetic"
        assert c._beat_clock() is None
        c.session.unblock_entries("clock_skew")
        assert c._beat_clock() is not None
        c._clock_epoch += 1                                   # a clock fault voids the proof
        assert c._beat_clock() is None
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ R13 / R14 (Risk at a317db0)

def test_r13_a_replayed_minute_never_revives_liveness_after_a_backward_reanchor():
    """Risk's sequence: proven 12:00:00 credits "12:01" (60 s ahead, allowed); +241 s a
    cached "12:00" is plausible but older than the high-water mark: no re-anchor; +272 s a
    replayed "12:01" is not newer than the mark: no renewal."""
    clk = _Clk((2027, 1, 5, 17, 0, 0))                        # 12:00:00 New York
    sp = _sp(clk)
    sp.on_time("12:01")
    assert sp._beat_at == 0.0
    clk.step(241.0)
    sp.on_time("12:00")
    assert _hm(sp._beat_ref) == "12:01"                       # never anchors backwards
    clk.step(31.0)
    sp.on_time("12:01")
    assert sp._beat_at == 0.0                                 # liveness not renewed
    clk.step(60.0)
    sp.on_time("12:05")                                       # the next genuine tick: plausible, newer
    assert sp._beat_at == 332.0 and _hm(sp._beat_ref) == "12:05"


def test_r13_a_reconnect_whose_cached_beat_was_credited_waits_for_the_next_tick():
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    assert sp._beat_at == 0.0
    clk.step(60.0)
    sp.reset()                                                # reconnect: a new socket
    sp.on_time("04:37")                                       # the cached connect beat again
    assert sp._beat_at is None and sp._beat_ref is None       # no credit, no anchor
    clk.step(110.0)
    sp.on_time("04:40")                                       # the next genuine tick
    assert sp._beat_at == 170.0 and _hm(sp._beat_ref) == "04:40"


def test_r13_the_high_water_mark_survives_an_upstream_reset_too():
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    clk.step(245.0)                                           # liveness lost
    sp.reset(new_socket=False)
    sp.on_time("04:37")                                       # replay: never anchors
    assert sp._beat_ref is None and sp._beat_at is None


def _r16_reopened():
    """Risk R16: "04:37" credited on socket A at 04:37:05 New York; socket B opens at
    04:37:15 with a valid clock proof and replays the cached "04:37" (high-water rejected:
    its arrival credit waits)."""
    clk = _Clk((2027, 1, 5, 9, 37, 5))
    sp = _sp(clk)
    sp.on_time("04:37")
    assert sp._beat_at == 0.0
    clk.step(10.0)
    sp.reset()                                                # socket B
    sp.on_time("04:37")
    assert sp._beat_at is None and sp._beat_ref is None and sp._beat_credit
    return clk, sp


def test_r16_a_same_burst_newer_beat_never_takes_the_waiting_credit():
    clk, sp = _r16_reopened()
    sp.on_time("04:38")                                       # same burst, +45 s: plausible
    assert sp._beat_at is None and sp._beat_ref is None       # ignored ...
    assert sp._beat_credit and sp._beat_held_at == 10.0       # ... credit and floor kept


@pytest.mark.parametrize("after_s, counts", [(29.0, False), (30.0, True)])
def test_r16_the_waiting_credit_needs_the_full_gap_after_the_rejected_receipt(after_s, counts):
    clk, sp = _r16_reopened()
    clk.step(after_s)
    sp.on_time("04:38")
    if counts:
        assert sp._beat_at == 40.0 and _hm(sp._beat_ref) == "04:38" and not sp._beat_credit
    else:
        assert sp._beat_at is None and sp._beat_ref is None
        assert sp._beat_credit and sp._beat_held_at == 10.0   # floor not moved
        clk.step(1.0)                                         # +30 s from the rejected receipt
        sp.on_time("04:38")
        assert sp._beat_at == 40.0 and _hm(sp._beat_ref) == "04:38"


def test_r16_the_rejected_receipt_survives_a_same_socket_reset_but_not_a_new_socket():
    clk, sp = _r16_reopened()
    clk.step(5.0)
    sp.reset(new_socket=False)                                # upstream 1101 on socket B
    sp.on_time("04:38")                                       # +5 s: still inside the gap
    assert sp._beat_at is None and sp._beat_credit and sp._beat_held_at == 10.0
    sp.reset()                                                # socket C
    assert sp._beat_held_at is None


@pytest.mark.parametrize("age_s, ok", [(240.0, True), (241.0, False), (-60.0, True), (-61.0, False)])
def test_r14_exact_plausibility_bounds_in_seconds(age_s, ok):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr.account_proof import beat_instant
    start = datetime(2027, 1, 5, 9, 37, 0, tzinfo=timezone.utc)   # 04:37:00 New York
    got = beat_instant("04:37", start + timedelta(seconds=age_s), ZoneInfo("America/New_York"))
    assert (got == start) is ok and (got is None) is (not ok)


def test_r14_a_fall_back_hour_beat_resolves_to_the_right_utc_instant():
    """2026-11-01 01:30 New York happens twice (EDT 05:30Z, then EST 06:30Z)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr.account_proof import beat_instant
    ny = ZoneInfo("America/New_York")
    first = datetime(2026, 11, 1, 5, 31, tzinfo=timezone.utc)
    second = datetime(2026, 11, 1, 6, 31, tzinfo=timezone.utc)
    assert beat_instant("01:30", first, ny) == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    assert beat_instant("01:30", second, ny) == datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)


def test_r14_a_beat_across_the_fall_back_counts_with_utc_advance():
    """01:58 EDT then, 180 s later, 01:01 EST: the wall reads backwards but UTC advanced
    3 min (d from UTC instants), so the tick counts."""
    clk = _Clk((2026, 11, 1, 5, 58, 30))                      # 01:58:30 EDT
    sp = _sp(clk)
    sp.on_time("01:58")
    clk.step(180.0)                                           # 06:01:30Z = 01:01:30 EST
    sp.on_time("01:01")
    assert sp._beat_at == 180.0


def test_r14_a_spring_gap_beat_is_never_a_reading():
    """2027-03-14 02:30 New York does not exist (02:00 -> 03:00)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr.account_proof import beat_instant
    at = datetime(2027, 3, 14, 7, 2, tzinfo=timezone.utc)      # 03:02 EDT
    assert beat_instant("02:30", at, ZoneInfo("America/New_York")) is None
    # read as EST (fold 0) a gap "02:30" would be 07:30Z: still never a reading at 07:30:30Z
    assert beat_instant("02:30", datetime(2027, 3, 14, 7, 30, 30, tzinfo=timezone.utc),
                        ZoneInfo("America/New_York")) is None
    assert beat_instant("03:01", at, ZoneInfo("America/New_York")) == datetime(2027, 3, 14, 7, 1, tzinfo=timezone.utc)
    assert beat_instant("01:59", at, ZoneInfo("America/New_York")) == datetime(2027, 3, 14, 6, 59, tzinfo=timezone.utc)


def test_r14_the_beat_clock_extrapolates_and_refuses_a_wall_step():
    """_beat_clock: the last judged instant plus monotonic elapsed; a wall-clock step past
    MAX_CLOCK_SKEW_S (monotonic did not move with it) gives no time, so no credit."""
    from stock_agent.ibkr import client as cl

    async def go():
        ib, c = await _connected()
        skip = _skip(c, ib)
        await c.get_account()                                 # a judged, in-bounds clock proof
        t = c._beat_clock()
        assert t is not None and abs((t - ib.now).total_seconds()) < 1.0
        skip[0] = 100.0                                       # wall and monotonic together
        t = c._beat_clock()
        assert t is not None and abs((t - ib.now).total_seconds()) < 1.0
        ib.now += timedelta(seconds=cl.MAX_CLOCK_SKEW_S + 1)  # a wall step alone
        assert c._beat_clock() is None
        before = c.stream._beat_at
        ib.heartbeat(ib.now.strftime("%H:%M"))
        assert c.stream._beat_at == before                    # no time: no credit
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ Risk 30 Dec 2026: a stale first stamp keeps the credit


def _fresh(wall=(2026, 12, 29, 20, 13, 5), ok=True):
    """r6 phase: connect at 15:13:05 New York; the genuine ticks at hh:mm:30 (15:13, 15:16)."""
    clk = _Clk(wall)
    clk.ok = ok
    return clk, _sp(clk)


def _stale_only(sp):
    assert sp._beat_at is None and sp._beat_ref is None and sp.heartbeat_age() is None


@pytest.mark.parametrize("stale", ["15:09", "13:37"])       # (A) 245 s old connect stamp / (B) burst
def test_fix_stale_first_then_genuine_on_a_fresh_socket_with_the_proof_present(stale):
    clk, sp = _fresh()
    sp.on_time(stale)
    _stale_only(sp)
    assert sp._beat_hwm is None and sp._beat_credit and sp._beat_held_at == 0.0
    clk.step(25.0)
    for _ in range(3):
        sp.on_time("15:13")                                   # p = 25 s: inside the floor
    _stale_only(sp)
    assert sp._beat_credit and sp._beat_held_at == 0.0        # floor never moved
    clk.step(180.0)
    for _ in range(3):
        sp.on_time("15:16")                                   # p + 180 = 205 s: the credit, once
    assert sp._beat_at == 205.0 and _hm(sp._beat_ref) == "15:16" and not sp._beat_credit
    assert sp.heartbeat_age() == 0.0


def test_fix_stale_first_then_genuine_at_p_over_30_is_credited_at_its_own_receipt():
    clk, sp = _fresh((2026, 12, 29, 20, 10, 35))              # 5 s after the 15:10 tick
    sp.on_time("15:06")                                       # 275 s old: stale
    _stale_only(sp)
    clk.step(175.0)
    for _ in range(3):
        sp.on_time("15:13")                                   # p = 175 s
    assert sp._beat_at == 175.0 and _hm(sp._beat_ref) == "15:13" and not sp._beat_credit


def test_fix_stale_first_then_genuine_with_a_delayed_clock_proof():
    clk, sp = _fresh(ok=False)
    sp.on_time("15:09")                                       # provisional
    assert sp._beat_pending is not None and sp._beat_credit
    clk.step(3.0)
    clk.ok = True
    sp.clock_proven()                                         # judged as of its arrival: stale
    _stale_only(sp)
    assert sp._beat_pending is None and sp._beat_credit and sp._beat_held_at == 0.0
    assert sp._beat_hwm is None
    clk.step(202.0)
    sp.on_time("15:16")
    assert sp._beat_at == 205.0


def test_fix_a_genuine_candidate_after_a_stale_one_waits_for_its_own_proof():
    clk, sp = _fresh()
    sp.on_time("15:09")                                       # stale, judged at once
    clk.step(40.0)
    clk.ok = False                                            # a clock block lands
    sp.on_time("15:13")                                       # provisional, at its own receipt
    _stale_only(sp)
    assert sp._beat_pending == ("15:13", 40.0)
    clk.step(5.0)
    clk.ok = True
    sp.clock_proven()
    assert sp._beat_at == 40.0 and not sp._beat_credit        # as of its receipt, not the proof


def test_fix_no_proof_or_no_callback_gives_no_credit():
    clk, sp = _fresh(ok=False)
    sp.on_time("15:09")
    clk.step(40.0)
    sp.on_time("15:13")                                       # the slot is held: ignored
    clk.step(180.0)
    sp.on_time("15:16")
    _stale_only(sp)
    assert sp._beat_hwm is None and sp._beat_credit
    clk2, sp2 = _fresh()
    sp2._proven_now = lambda: None                            # the owner never wired a clock
    sp2.on_time("15:13")
    clk2.step(180.0)
    sp2.on_time("15:16")
    _stale_only(sp2)


@pytest.mark.parametrize("after_s, counts", [(29.0, False), (30.0, True)])
def test_fix_the_floor_runs_from_the_stale_receipt(after_s, counts):
    clk, sp = _fresh((2026, 12, 29, 20, 13, 20))
    sp.on_time("15:09")                                       # 260 s old
    clk.step(after_s)
    sp.on_time("15:13")                                       # a plausibly newer minute
    if counts:
        assert sp._beat_at == after_s and not sp._beat_credit
    else:
        _stale_only(sp)
        assert sp._beat_credit and sp._beat_held_at == 0.0


def test_fix_stale_then_cached_newer_minute_in_one_burst_gets_no_credit():
    clk, sp = _fresh()
    sp.on_time("13:37")
    clk.step(0.5)
    for stamp in ["13:37"] * 5 + ["15:13"] * 3 + ["11:58"] * 4:   # one burst, a newer minute inside
        sp.on_time(stamp)
    _stale_only(sp)
    assert sp._beat_hwm is None and sp._beat_credit and sp._beat_held_at == 0.0


def test_fix_stale_first_then_genuine_on_a_reconnect_keeps_the_high_water_mark():
    clk, sp = _fresh((2026, 12, 29, 20, 13, 35))
    sp.on_time("15:13")                                       # socket A: credited
    assert sp._beat_at == 0.0
    hwm = sp._beat_hwm
    clk.step(60.0)
    sp.reset()                                                # socket B
    sp.on_time("15:09")                                       # stale connect stamp
    _stale_only(sp)
    assert sp._beat_hwm == hwm and sp._beat_credit and sp._beat_held_at == 60.0
    clk.step(35.0)
    sp.on_time("15:13")                                       # the cached minute: HWM-rejected
    _stale_only(sp)
    assert sp._beat_credit and sp._beat_held_at == 60.0       # floor not moved
    clk.step(85.0)
    sp.on_time("15:16")                                       # newer, after the floor: credited
    assert sp._beat_at == 180.0 and _hm(sp._beat_ref) == "15:16"


def test_fix_stale_first_with_a_delayed_proof_on_a_reconnect():
    clk, sp = _fresh((2026, 12, 29, 20, 13, 35))
    sp.on_time("15:13")
    clk.step(60.0)
    sp.reset()
    clk.ok = False
    sp.on_time("15:09")
    clk.step(2.0)
    clk.ok = True
    sp.clock_proven()
    _stale_only(sp)
    assert sp._beat_held_at == 60.0 and sp._beat_credit
    clk.step(118.0)
    sp.on_time("15:16")
    assert sp._beat_at == 180.0


def test_fix_no_second_credit_after_a_same_socket_reset():
    clk, sp = _fresh()
    sp.on_time("15:09")
    clk.step(40.0)
    sp.on_time("15:13")
    assert sp._beat_at == 40.0 and not sp._beat_credit
    clk.step(10.0)
    sp.reset(new_socket=False)                                # 1100 on the same socket
    sp.on_time("15:09")                                       # stale: never restores a credit
    assert not sp._beat_credit
    clk.step(40.0)
    sp.on_time("15:14")                                       # newer: anchors only
    assert sp._beat_at is None and _hm(sp._beat_ref) == "15:14"


def test_fix_the_stale_floor_survives_a_same_socket_reset_but_not_a_new_socket():
    clk, sp = _fresh()
    sp.on_time("15:09")
    clk.step(5.0)
    sp.reset(new_socket=False)
    clk.step(5.0)
    sp.on_time("15:13")                                       # +10 s from the stale receipt
    _stale_only(sp)
    assert sp._beat_credit and sp._beat_held_at == 0.0
    sp.reset()
    assert sp._beat_held_at is None and sp._beat_credit


def test_fix_a_stale_stamp_alone_never_proves_liveness():
    from types import SimpleNamespace
    clk, sp = _fresh()
    w = SimpleNamespace(updateAccountValue=None, accountDownloadEnd=None, updateAccountTime=None)
    sp.install(w)
    w.updateAccountValue("AccountReady", "true", "", LIVE)
    w.updateAccountValue("TradingType-S", "STKNOPT", "", LIVE)
    w.accountDownloadEnd(LIVE)
    for _ in range(3):
        sp.on_time("15:09")
        clk.step(60.0)
        sp.on_time("13:37")
        clk.step(60.0)
    _stale_only(sp)
    assert sp._beat_hwm is None and sp.reason() == "no account-time heartbeat in 240 s"
    clk.step(30.0)
    w.updateAccountTime("15:19")                              # genuine at 15:19:35: the credit
    assert sp.reason() is None


# ------------------------------------------------------------------ Risk YES on 6fc51a1: two more


def _stop(cid="sa-stop-1", price=30.0):
    return req(side="sell", qty=1, type="stop", stop_price=price, limit_price=None, time_in_force="gtc",
               position_intent="sell_to_close", client_order_id=cid)


def _minute(ib, back_s=0.0):
    """MiniIB's "HH:MM" beat (UTC, make()'s gateway_beat_tz) of ib.now minus ``back_s``."""
    return (ib.now - timedelta(seconds=back_s)).strftime("%H:%M")


def _beat3(ib, stamp):
    for _ in range(3):                                         # each tick delivered 3 times (real)
        ib.heartbeat(stamp)


LATER_BURST_B_S, LATER_BURST_TICK1_S, LATER_BURST_TICK2_S = 70.0, 90.0, 270.0


def test_fix_later_burst_lapses_every_write_without_a_latch_then_recovers_before_420_s():
    """Risk on 6fc51a1 (missing test 1). No connect beat; the first judged candidate is a
    stale burst ``b`` = 70 s after download end (b > 30); a genuine tick 20 s later is inside
    the 30 s floor and rejected; past 240 s the regime proof lapses: state "window", every
    write refused (BUY, exit, stop, replace, own cancel), no durable latch; the next tick
    (270 s) takes the kept credit and writes recover before 420 s. Nothing reached the fake
    during the lapse and the resting native GTC stop is untouched throughout.
    Alert hook (for the lapse-alert assertions, added when the branches are combined):
    ``alerts`` collects every session alert (level, title, body, key); ``marks`` holds its
    length at each phase ("lapse_start", "lapse_end")."""
    async def go():
        ib, c = make()
        ib.heartbeat_ts = ""                                   # no connect beat at all
        own_lot(c, ib, 2)
        alerts: list[tuple] = []
        c.session.alert = lambda *a: alerts.append(a)
        marks: dict[str, int] = {}
        assert await c.connect()
        skip = _skip(c, ib)
        await c.get_account()                                  # this connection's clock proof
        st = c.stream
        assert st._beat_at is None and st._beat_credit and c._live_regime_state() == ("ok", None)
        placed_stop = await c.submit_order(_stop())            # the resting native protective stop
        resting = ib._trades[-1]
        assert resting.order.orderType == "STP" and resting.order.tif == "GTC"

        def untouched():
            assert resting.orderStatus.status == "PreSubmitted" and resting.order.auxPrice == 30.0
            assert resting.order.orderId not in ib.cancelled

        placed = len(ib.placed)
        untouched()
        skip[0] = LATER_BURST_B_S                              # b > 30 s after download end
        for stamp in (_minute(ib, 93 * 60),) * 6 + (_minute(ib, 252 * 60),) * 4:
            ib.heartbeat(stamp)                                # the stale burst (OLD minutes)
        assert st._beat_at is None and st._beat_hwm is None and st._beat_credit
        held_at = st._beat_held_at
        assert held_at is not None and c.session._mono() - held_at < 1.0
        skip[0] = LATER_BURST_TICK1_S                          # genuine, 20 s inside the floor
        _beat3(ib, _minute(ib))
        assert st._beat_at is None and st._beat_credit and st._beat_held_at == held_at
        skip[0] = 241.0                                        # past the 240 s regime bound
        marks["lapse_start"] = len(alerts)
        state, why = c._live_regime_state()
        assert state == "window" and why == c.LIVE_REGIME_LAPSED_TEXT
        oid = placed_stop.id
        # one live SELL per contract refuses a second exit/stop before this gate, so the
        # exit and stop gates are pinned at require_write; replace and cancel run for real
        for op in ("submit", "replace", "cancel"):
            with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
                c.session.require_write(op, risk_reducing=True)
        for call in (lambda: c.submit_order(req(client_order_id="sa-lapse-buy")),
                     lambda: c.replace_order(oid, stop_price=31.0),
                     lambda: c.cancel_order(oid)):
            with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
                await call()
        assert len(ib.placed) == placed and ib.cancelled == []  # nothing reached the fake
        untouched()
        assert c._all_writes_latch is None                     # no durable latch (option B)
        assert not [a for a in alerts if a[3] == "ibkr:all-writes-held"]
        skip[0] = LATER_BURST_TICK2_S                          # the next tick: the kept credit
        _beat3(ib, _minute(ib))
        assert st._beat_at is not None and not st._beat_credit and st.reason() is None
        marks["lapse_end"] = len(alerts)
        assert c.session._mono() - st._beat_at < 1.0
        assert c._live_regime_state() == ("ok", None)          # before the 420 s latch
        c.session.require_write("cancel", risk_reducing=True)  # writes recover
        c.session.require_write("submit", risk_reducing=True)
        assert c._all_writes_latch is None and len(ib.placed) == placed and ib.cancelled == []
        untouched()
        assert marks["lapse_start"] <= marks["lapse_end"] <= len(alerts)
        assert not [a for a in alerts[:marks["lapse_start"]] if a[3] == "ibkr:regime-lapse"]
        lapse_pages = [a for a in alerts[marks["lapse_start"]:marks["lapse_end"]] if a[3] == "ibkr:regime-lapse"]
        assert len(lapse_pages) == 1
        assert lapse_pages[0] == (
            "critical",
            c.LIVE_REGIME_LAPSE_TITLE,
            f"{c.LIVE_REGIME_LAPSED_TEXT}. {c.LIVE_REGIME_LAPSE_BODY}",
            "ibkr:regime-lapse",
        )
        assert not [a for a in alerts[marks["lapse_end"]:] if a[3] == "ibkr:regime-lapse"]
        assert c._regime_lapse_paged is False                  # re-armed once proof recovered
        skip[0] = LATER_BURST_TICK2_S + 241.0                  # a second lapse fires once again
        c._live_regime_tick()
        assert len([a for a in alerts if a[3] == "ibkr:regime-lapse"]) == 2
        assert not [a for a in alerts if a[3] == "ibkr:all-writes-held"]
        assert c._all_writes_latch is None
        untouched()
        await c.aclose()
    run(go())


def test_fix_write_mode_buy_waits_for_the_beat_credit_and_every_other_proof():
    """Risk on 6fc51a1 (missing test 2), write_enabled marker, Read-Only API off. A stale
    connect beat (280 s old) keeps the credit; a BUY is refused (nothing placed) before the
    credit, inside the floor (p = 25 s), and with the credit but a failed spend read; it is
    placed exactly once when every proof holds."""
    async def go():
        ib, c = make()
        ib.heartbeat_ts = _minute(ib, 280.0)                   # the stale connect beat
        assert await c.connect()
        skip = _skip(c, ib)
        st = c.stream
        await c.get_account()
        assert st._beat_at is None and st._beat_credit and st._beat_hwm is None
        assert c.writable and c._live_regime_state() == ("ok", None)
        with pytest.raises(BrokerError, match="stream liveness is not proven"):
            await c.submit_order(req(client_order_id="sa-w-1"))
        assert len(ib.placed) == 0
        skip[0] = 25.0                                         # p = 25 s: inside the floor
        _beat3(ib, _minute(ib))
        assert st._beat_at is None and st._beat_credit
        with pytest.raises(BrokerError, match="stream liveness is not proven"):
            await c.submit_order(req(client_order_id="sa-w-2"))
        assert len(ib.placed) == 0
        skip[0] = 205.0                                        # p + 180: the credit
        _beat3(ib, _minute(ib))
        assert st._beat_at is not None and not st._beat_credit and st.reason() is None
        ib.multi_answers = False                               # another proof fails: the spend read
        with pytest.raises(BrokerError, match="request-scoped account read failed"):
            await c.submit_order(req(client_order_id="sa-w-3"))
        assert len(ib.placed) == 0
        ib.multi_answers = True
        assert c._live_regime_state() == ("ok", None)
        await c.submit_order(req(client_order_id="sa-w-4"))    # every proof holds: placed once
        assert len(ib.placed) == 1 and ib.placed[0][1].action == "BUY"
        assert ib.cancelled == []
        await c.aclose()
    run(go())
