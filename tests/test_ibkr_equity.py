"""Focused tests: IBKR session layer + stock side (synthetic ids and prices only)."""

from __future__ import annotations

import dataclasses

import asyncio
from datetime import date, datetime, timezone

import pytest

from stock_agent.broker import BrokerError, OrderRequest
from stock_agent.ibkr import calendar as cal
from stock_agent.ibkr.client import IbkrClient
from stock_agent.ibkr.ib_types import Contract
from stock_agent.ibkr.mapping import StopExpectation, correction_key
from stock_agent.ibkr.ports import MemoryOrderStore
from stock_agent.ibkr.session import IbkrSettings
from tests.ibkr_mini_fake import AccountValue, Execution, Fill, MiniIB, Position, proven_rows

LIVE = "U0000001"
PAPER = "DU0000001"


class PersistentStore(MemoryOrderStore):
    persistent = True


_MARKER: dict[str, str] = {}


def write_marker(d, *, status="ready\n", mode="write_enabled\n", settings="verified_by_operator\n"):
    for name, text in (("status", status), ("mode", mode), ("settings", settings)):
        (d / name).write_text(text)
        (d / name).chmod(0o644)
    return str(d / "mode")


@pytest.fixture(autouse=True)
def _gateway_marker(tmp_path):
    _MARKER["path"] = write_marker(tmp_path)
    yield
    _MARKER.clear()


def make(accounts=(LIVE,), *, pin=LIVE, allow=True, **ib_kw):
    ib = MiniIB(accounts, **ib_kw)
    s = IbkrSettings(account=pin, allow_live=allow, ack_timeout=0.2, connect_timeout=0.5, request_timeout=1.0,
                     gateway_mode_file=_MARKER["path"], entry_stage=3,
                     # lead 29 Dec 2026: live pins margin_no_borrow; paper keeps cash
                     expected_regime="margin_no_borrow" if allow is True else "cash",
                     gateway_beat_tz="UTC")     # rule 4: MiniIB's "HH:MM" beats follow ib.now (UTC)
    # the client's local clock follows the fake gateway's (a skew test moves one of them)
    c = IbkrClient(ib=ib, settings=s, order_store=PersistentStore(), poll_s=0.01, clock=lambda: ib.now)
    c._bracket_confirm_s = 0.0      # the bracket UNKNOWN confirmation reads run back to back here
    ib.values = proven_rows(pin)        # entries need a proven account read (account_proof)
    skip_clock(c)
    connect_beat_follows_now(ib)
    return ib, c


def a_minute_later(ib, c):
    """R13: a reconnect a minute later (wall and monotonic together, R14), so its connect
    beat is a newer minute than the one already credited, as a real one is after the next
    tick; the same cached minute would (rightly) wait for that tick."""
    from datetime import timedelta
    ib.now += timedelta(seconds=60)
    c.skip += 60


def connect_beat_follows_now(ib):
    """Rule 4: the Gateway stamps the connect batch's updateAccountTime with its current
    minute. While a test leaves MiniIB's default connect beat alone, send ib.now's "HH:MM"
    (in ib.beat_zone; UTC as make()'s settings, or the production default where a test runs
    the real settings) instead, so a test that moves ib.now still gets a plausible beat. A
    test that sets heartbeat_ts or calls heartbeat() keeps its own value."""
    default, inner = ib.heartbeat_ts, ib.connectAsync
    ib.beat_zone = timezone.utc

    async def connect(*a, **kw):
        if ib.heartbeat_ts == default and default:
            stamp = ib.now.astimezone(ib.beat_zone).strftime("%H:%M")
            ib.heartbeat_ts = stamp
            try:
                return await inner(*a, **kw)
            finally:
                if ib.heartbeat_ts == stamp:
                    ib.heartbeat_ts = default
        return await inner(*a, **kw)
    ib.connectAsync = connect


def skip_clock(c):
    """The session's monotonic clock plus ``c.skip`` seconds; the post-fill settle wait
    advances it instead of sleeping."""
    real = c.session._mono
    c.skip = 0.0
    c.session._mono = lambda: real() + c.skip

    async def settle(seconds):
        c.skip += seconds
    c._settle_sleep = settle
    clock_spacing(c)


def clock_spacing(c):
    """The reqCurrentTime spacing (CLOCK_SPACING_S) waits on its own skipped clock, not the
    session's (so no account/heartbeat age moves); the fake Gateway's gap rule reads it."""
    from tests.fakes.ibkr import pin_clock_round_trip
    c.clock_skip = 0.0
    pin_clock_round_trip(c, c.session._mono, lambda: c.clock_skip)   # wall and monotonic simulated together

    async def wait(seconds):
        c.clock_skip += seconds
    c._clock_sleep = wait
    if hasattr(c.ib, "mono") and not isinstance(getattr(type(c.ib), "mono", None), property):
        c.ib.mono = c._clock_mono    # (the IBSG fake's own ``mono`` is its clock property, left alone)


def run(coro):
    return asyncio.run(coro)


def stock(sym="SPYX", con=None):
    """N2: the conId MiniIB.qualifyContractsAsync gives the symbol (SPYX = 1340)."""
    return Contract(secType="STK", symbol=sym, localSymbol=sym,
                    conId=con if con is not None else 1000 + sum(map(ord, sym)))


def own_lot(c, ib, qty, sym="SPYX", *, perm=900900, account=LIVE):
    """M1: an exit needs shares the bot itself bought: journal an own (prior-day) buy of
    `qty` and let IBKR show the position."""
    ref = f"sa-lot-{sym.lower()}"
    c.orders.record_intent(ref, client_id=c.settings.client_id, submitted_at=datetime(2026, 11, 2, tzinfo=timezone.utc),
                           qty=qty)
    c.orders.record_ids(ref, order_id=900, perm_id=perm)
    ex = Execution(execId=f"0000lot.{sym}", time=datetime(2026, 11, 2, 15, tzinfo=timezone.utc), acctNumber=account,
                   side="BOT", shares=qty, price=40.0, permId=perm, clientId=c.settings.client_id, orderId=900,
                   cumQty=qty, orderRef=ref)
    c.fills.record_execution(stock(sym), ex)
    ib.positions = [Position(account, stock(sym), qty, 40.0)]


def req(**kw):
    base = dict(symbol="SPYX", side="buy", qty=1, type="limit", time_in_force="day", client_order_id="sa-1",
                position_intent="buy_to_open", limit_price=50.0)
    base.update(kw)
    return OrderRequest(**base)


async def connected(c):
    """Connect, then one account read so entries have this connection's account proof."""
    ok = await c.connect()
    if ok:
        try:
            await c.get_account()
        except BrokerError:
            pass
    return ok


# ------------------------------------------------------------------ settings / gate


def test_settings_from_env_and_problems():
    s = IbkrSettings.from_config(None, {"IBKR_PORT": "4002", "IBKR_CLIENT_ID": "17", "IBKR_ACCOUNT": " X ",
                                        "IBKR_ALLOW_LIVE": "true"})
    assert (s.port, s.client_id, s.account, s.allow_live) == (4002, 17, "X", True)
    assert IbkrSettings(host="10.0.0.5").problem()
    assert IbkrSettings(client_id=0).problem()
    assert IbkrSettings(client_id=90).problem()
    assert IbkrSettings().problem() is None


def paper_marker(monkeypatch):
    """G5 (Security r3 138f1dd5): paper mode reads only the paper marker path, always strictly
    (owner + 0644). Tests point that fixed path at this test's marker, owned by this uid."""
    import os
    from pathlib import Path

    from stock_agent.ibkr import gateway_marker

    monkeypatch.setattr(gateway_marker, "PAPER_MODE_FILE", Path(_MARKER["path"]))
    monkeypatch.setattr(gateway_marker, "_paper_health_uid", os.geteuid)
    return _MARKER["path"]


@pytest.mark.parametrize("accounts,pin,allow,writable,reason,port,regime", [
    ((LIVE,), LIVE, True, True, None, 4001, "margin_no_borrow"),
    ((LIVE,), LIVE, False, False, "IBKR_ALLOW_LIVE", 4001, "cash"),
    ((LIVE,), "", True, False, "not pinned", 4001, "margin_no_borrow"),
    ((LIVE,), "U0000009", True, False, "does not match", 4001, "margin_no_borrow"),
    ((PAPER,), PAPER, False, True, None, 4002, "cash"),
    ((PAPER,), PAPER, False, True, None, 4002, "regt"),            # Security 218be1e2: paper may pin regt
    # paper gate G2: never cross-wired, in either direction; a port is not identity
    ((PAPER,), PAPER, False, False, "IBKR_PORT 4002", 4001, "cash"),       # paper id, live port
    ((PAPER,), PAPER, True, False, "live mode refuses a paper identity", 4001, "cash"),
    ((PAPER,), PAPER, True, False, "live mode refuses a paper identity", 4002, "cash"),
    ((LIVE,), LIVE, True, False, "IBKR_PORT 4001", 4002, "margin_no_borrow"),   # live id, paper port
    ((LIVE,), LIVE, False, False, "IBKR_ALLOW_LIVE is not true", 4002, "cash"),  # live id, paper config
    ((PAPER,), "DU0000002", False, False, "does not match", 4002, "cash"),       # wrong paper id, right port
    ((PAPER,), PAPER, False, False, "exactly cash or regt", 4002, "portfolio"),
    ((PAPER,), PAPER, False, False, "exactly cash or regt", 4002, ""),
    ((LIVE,), LIVE, True, False, "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow", 4001, "regt"),   # live is margin_no_borrow only
    ((LIVE,), LIVE, True, False, "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow", 4001, ""),
    ((LIVE,), LIVE, True, False, "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow", 4001, "cash"),   # lead 29 Dec 2026
    ((LIVE,), LIVE, None, False, "unknown mode", 4001, "cash"),               # neither true nor false
    ((PAPER,), PAPER, None, False, "unknown mode", 4002, "cash"),
])
def test_live_gate(accounts, pin, allow, writable, reason, port, regime, monkeypatch):
    async def go():
        if allow is False:
            paper_marker(monkeypatch)
        ib, c = make(accounts, pin=pin, allow=allow)
        c.settings = c.session.settings = dataclasses.replace(c.settings, port=port, expected_regime=regime)
        assert await connected(c) is True
        assert c.ready and c.writable is writable
        assert c.is_paper is accounts[0].startswith("DU")
        assert c.account_fingerprint and len(c.account_fingerprint) == 12
        if not writable:
            assert reason in c.write_reason
            await c.get_positions()  # reads still work
            with pytest.raises(BrokerError) as e:
                await c.submit_order(req())
            assert e.value.kind == "guard"
            if c._all_writes_latch is None:
                assert reason in e.value.message and "read-only" in e.value.message
            else:   # Risk 12-28 Q3: the live regime clock runs under the identity gate and latched
                assert "every write held" in e.value.message and reason in c.write_reason
            assert reason in (c.session.exit_write_reason or "")              # exits / stops refused too
            assert ib.placed == [] and ib.cancelled == []
        await c.aclose()
    run(go())


@pytest.mark.parametrize("allow,acct,port,actual", [(True, LIVE, 4001, 4002), (False, PAPER, 4002, 4001)])
def test_endpoint_fallback_refuses_every_write(allow, acct, port, actual, monkeypatch):
    """Risk addendum 78a2c069 item 2: the socket must be on exactly the pinned host:port; an
    SDK/endpoint fallback to the other mode's port refuses entries and exits, nothing placed."""
    async def go():
        if allow is False:
            paper_marker(monkeypatch)
        ib, c = make((acct,), pin=acct, allow=allow)
        c.settings = c.session.settings = dataclasses.replace(c.settings, port=port)
        ib.actual_port = actual
        assert await connected(c) is True
        assert c.ready and not c.writable
        assert "connected endpoint" in c.write_reason and "connected endpoint" in c.session.exit_write_reason
        with pytest.raises(BrokerError):
            await c.submit_order(req())
        assert ib.placed == [] and ib.cancelled == []
        await c.aclose()
    run(go())


def test_paper_mode_never_reads_its_marker_non_strictly(monkeypatch, tmp_path):
    """G5: in paper mode the marker is the paper path read strictly with the paper health uid:
    a file owned by another uid, or a missing paper health user, is not ok; a caller's
    strict=False is ignored; the live default path is refused in paper mode."""
    import os

    from stock_agent.ibkr import gateway_marker as gm

    path = paper_marker(monkeypatch)
    assert gm.marker_state(path).ok
    monkeypatch.setattr(gm, "_paper_health_uid", lambda: os.geteuid() + 1)
    st = gm.marker_state(path, strict=False)
    assert st.kind == "invalid" and "owner" in st.reason
    assert gm.marker_state(path, strict=False, paper_uid=os.geteuid() + 1).kind == "invalid"
    monkeypatch.setattr(gm, "_paper_health_uid", lambda: None)
    st = gm.marker_state(path, strict=False)
    assert st.kind == "invalid" and "ibkr-stage2-paper-health" in st.reason
    os.chmod(path, 0o664)
    assert gm.marker_state(path, paper_uid=os.geteuid()).kind == "invalid"
    assert gm.mode_path_reason(False, gm.DEFAULT_MODE_FILE) == "paper mode needs the paper gateway health marker path"
    assert gm.mode_path_reason(False, tmp_path / "elsewhere" / "mode") is not None
    assert gm.mode_path_reason(True, path) == "live mode refuses the paper gateway health marker"
    assert gm.mode_path_reason(None, path) is not None
    # live default path, live user and strict rule unchanged
    assert gm.mode_path_reason(True, gm.DEFAULT_MODE_FILE) is None


def test_memory_id_map_keeps_client_read_only():
    async def go():
        ib = MiniIB()
        c = IbkrClient(ib=ib, settings=IbkrSettings(account=LIVE, allow_live=True, expected_regime="margin_no_borrow"))
        await connected(c)
        assert c.ready and not c.writable and "id map" in c.write_reason
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ connectivity


def test_gateway_down_never_raises_and_supervisor_retries():
    async def go():
        ib, c = make(fail_connect=2)
        c.session._rng = lambda: 0.0
        c.session.settings = IbkrSettings(account=LIVE, allow_live=True, max_backoff=0.01, ack_timeout=0.2)
        assert await connected(c) is False
        assert not c.ready and "connect failed" in c.status_reason
        with pytest.raises(BrokerError) as e:
            await c.get_positions()
        assert e.value.kind == "network"
        for _ in range(200):
            if c.ready:
                break
            await asyncio.sleep(0.01)
        assert c.ready and ib.connect_calls == 3
        await c.aclose()
    run(go())


def test_1100_bumps_generation_and_blocks_until_resync():
    async def go():
        ib, c = make()
        await connected(c)
        g = c.connection_generation
        ib.errorEvent.emit(-1, 1100, "lost", None)
        assert c.connection_generation == g + 1 and not c.ready
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req())
        assert e.value.kind == "network"
        with pytest.raises(BrokerError):
            await c.list_orders()
        ib.errorEvent.emit(-1, 1102, "restored", None)
        assert not c.ready  # restored but not yet reconciled
        # the reconnect for a fresh proof can land mid-resync (keyed reads answer a loop turn
        # later), so allow one supervisor backoff (0.5-1 s) before the next resync
        for _ in range(300):
            if c.ready:
                break
            await asyncio.sleep(0.01)
        assert c.ready and c.reconciled_generation == c.connection_generation
        await c.aclose()
    run(go())


def test_socket_drop_reconnects_and_info_codes_ignored():
    async def go():
        ib, c = make()
        await connected(c)
        ib.errorEvent.emit(-1, 2104, "farm ok", None)
        assert c.ready
        ib.disconnect()  # e.g. daily gateway restart
        assert not c.ready
        for _ in range(200):
            if c.ready:
                break
            await asyncio.sleep(0.01)
        assert c.ready and ib.connect_calls == 2
        await c.aclose()
        assert not ib.connected and ib.cancelled == []  # shutdown never cancels orders
    run(go())


def test_admission_and_generation_checked_right_before_send():
    async def go():
        ib, c = make()
        await connected(c)
        c.set_write_admission(lambda: "scan stale")
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req())
        assert e.value.kind == "guard" and "scan stale" in e.value.message and ib.placed == []
        c.set_write_admission(None)

        orig = c.get_order_by_client_id     # N2: qualification now precedes require_write

        async def bump_then(ref):
            got = await orig(ref)
            ib.errorEvent.emit(-1, 1101, "restored, data lost", None)
            return got
        c.get_order_by_client_id = bump_then
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req(client_order_id="sa-2"))
        assert e.value.kind == "guard" and "connection changed" in e.value.message and ib.placed == []
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ stock orders


def test_whole_shares_and_hours_guards():
    async def go():
        ib, c = make()
        await connected(c)
        for bad in (req(qty=1.5), req(type="stop", stop_price=40.0, limit_price=None, extended_hours=True),
                    req(type="market", limit_price=None, extended_hours=True), req(time_in_force="cls")):
            with pytest.raises(BrokerError) as e:
                await c.submit_order(bad)
            assert e.value.kind == "guard"
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_submit_limit_maps_fields_and_ids():
    async def go():
        ib, c = make()
        await connected(c)
        o = await c.submit_order(req(extended_hours=True, limit_price=50.004))
        contract, order = ib.placed[0]
        assert (order.orderType, order.tif, order.outsideRth, order.lmtPrice) == ("LMT", "DAY", True, 50.0)
        assert order.orderRef == "sa-1" and order.account == LIVE and order.totalQuantity == 1
        assert contract.exchange == "SMART" and contract.conId
        assert o.id == str(order.permId) and o.client_order_id == "sa-1" and o.status == "accepted"
        assert c.orders.lookup("sa-1").perm_id == order.permId
        # idempotent: same client id returns the existing order, nothing re-sent
        again = await c.submit_order(req())
        assert again.id == o.id and len(ib.placed) == 1
        assert (await c.get_order_by_client_id("sa-1")).id == o.id
        assert await c.get_order_by_client_id("sa-unknown") is None
        await c.aclose()
    run(go())


def test_reject_and_ack_timeout():
    async def go():
        ib, c = make()
        await connected(c)
        ib.reject_code = 201
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req())
        assert e.value.kind == "rejected" and e.value.code == 201 and not e.value.uncertain
        ib.reject_code, ib.ack = 0, ""
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req(client_order_id="sa-2"))
        assert e.value.uncertain and e.value.kind == "timeout"
        assert len(ib.placed) == 2  # never resubmitted on its own
        await c.aclose()
    run(go())


def test_sell_guard_counts_resting_stop_and_refuses_short():
    async def go():
        ib, c = make()
        ib.positions = [Position(LIVE, stock(), 3, 40.0)]
        await connected(c)
        ib.add_foreign(symbol="SPYX", action="SELL", qty=2, client_id=0)  # the owner's phone stop
        p = await c.get_position("SPYX")
        assert p.qty == 3 and p.qty_available == 1 and await c.free_shares("SPYX") == 1
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req(side="sell", qty=2, position_intent="sell_to_close"))
        # not reducing (over the free shares): refused as an entry, and R3 latches the
        # phone stop as foreign activity, so the entry path refuses first
        # (N2: a live foreign SELL on the contract also refuses any own SELL first)
        assert any(m in e.value.message for m in ("opening short", "foreign activity", "one live SELL"))
        with pytest.raises(BrokerError):
            await c.submit_order(req(symbol="ZZZ", side="sell", position_intent="sell_to_close"))
        with pytest.raises(BrokerError):
            await c.submit_order(req(side="sell", position_intent="sell_to_open"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_foreign_orders_are_watch_only_and_never_look_ours():
    async def go():
        ib, c = make()
        await connected(c)
        manual = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, client_id=0, ref="sa-9")
        api = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, client_id=33, order_id=4)
        views = {o.id: o for o in await c.list_orders()}
        m, a = views[str(manual.order.permId)], views[str(api.order.permId)]
        assert m.source == "ibkr::external_manual" and m.client_order_id == "foreign:sa-9"
        assert a.source == "ibkr::external_api"
        for oid in (m.id, a.id):
            with pytest.raises(BrokerError) as e:
                await c.cancel_order(oid)
            assert e.value.kind == "guard" and "watch-only" in e.value.message
        assert ib.cancelled == []
        await c.aclose()
    run(go())


def test_modify_error_does_not_fake_a_cancel():
    async def go():
        ib, c = make()
        own_lot(c, ib, 1)
        await connected(c)
        o = await c.submit_order(req(side="sell", type="stop", stop_price=30.0, limit_price=None,
                                     time_in_force="gtc", position_intent="sell_to_close"))
        ib.modify_error = 10148
        with pytest.raises(BrokerError) as e:
            await c.replace_order(o.id, stop_price=31.0)
        assert e.value.code == 10148
        # ib_async marked it Cancelled locally; the server still lists it as open
        ib._trades[0].orderStatus.status = "PreSubmitted"  # server re-read (openOrder/orderStatus)
        got = await c.get_order(o.id)
        assert got.status == "accepted"
        ib.modify_error = 0
        r = await c.replace_order(o.id, stop_price=31.0)
        assert r.id == o.id and r.stop_price == 31.0
        with pytest.raises(BrokerError):
            await c.replace_order(o.id, time_in_force="day")
        await c.cancel_order(o.id)
        assert ib.cancelled == [ib._trades[0].order.orderId]
        assert (await c.wait_terminal(o.id, timeout_s=0.1, poll_s=0.01)).status == "canceled"
        await c.aclose()
    run(go())


def test_verify_stops_proof():
    async def go():
        ib, c = make()
        own_lot(c, ib, 1)
        await connected(c)
        stop = req(side="sell", type="stop", stop_price=30.0, limit_price=None, time_in_force="gtc",
                   position_intent="sell_to_close", client_order_id="sa-stop")
        await c.submit_order(stop)
        ib.add_foreign(symbol="SPYX", action="SELL", qty=1, client_id=0, ref="sa-phone", aux=30.0)
        exp = [StopExpectation("SPYX", 1, 30.0, "sa-stop"), StopExpectation("SPYX", 1, 29.0, "sa-stop"),
               StopExpectation("SPYX", 1, 30.0, "sa-missing"), StopExpectation("SPYX", 1, 30.0, "sa-phone")]
        proofs = await c.verify_stops(exp)
        assert [p.protecting for p in proofs] == [True, False, False, False]
        assert proofs[0].status == "PreSubmitted" and proofs[0].order_id.isdigit()
        assert "stop price" in proofs[1].reason and proofs[2].reason.startswith("missing")
        assert "not our order" in proofs[3].reason
        ib.errorEvent.emit(-1, 1100, "lost", None)
        with pytest.raises(BrokerError):
            await c.verify_stops(exp[:1])
        await c.aclose()
    run(go())


def test_fills_journal_commission_and_corrections():
    async def go():
        ib, c = make()
        await connected(c)
        o = await c.submit_order(req(qty=3))
        t = ib._trades[0]
        f1 = ib.fill(t, 1, 50.0, "0001.01")
        ib.commissionReportEvent.emit(t, f1, type(f1.commissionReport)("0001.01", 1.09, "USD"))
        ib.fill(t, 2, 50.1, "0002.01")
        ib.executions[-1].execution.execId = "0002.02"  # correction of the same fill
        ib.execDetailsEvent.emit(t, ib.executions[-1])
        acts = await c.get_activities(order_id=o.id)
        assert {a["correction_key"] for a in acts} == {"0001", "0002"}
        first = [a for a in acts if a["correction_key"] == "0001"][0]
        assert first["commission"] == 1.09 and first["commission_currency"] == "USD"
        assert first["client_order_id"] == "sa-1" and first["source"] == "ibkr_execution" and not first["foreign"]
        assert [a for a in acts if a["correction_key"] == "0002"][0]["id"] == "0002.02"
        assert (await c.get_order(o.id)).status == "filled"
        assert await c.get_activities(("TRANS",)) == []
        assert correction_key("abc.def.03") == "abc.def"
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ account


def test_get_account_passes_one_capture_to_mapper():
    seen = {}

    def mapper(rows, *, at, usd_ledger_cash=None, unsettled_usd_debits="x"):
        seen.update(rows=rows, at=at, usd=usd_ledger_cash, unsettled=unsettled_usd_debits)
        return "ACCOUNT"

    async def go():
        ib, c = make()
        c._account_mapper = mapper
        ib.values = [AccountValue(LIVE, "TotalCashValue", "1000.5", "USD"),
                     AccountValue(LIVE, "CashBalance", "1000.5", "USD"),
                     AccountValue(LIVE, "CashBalance", "20", "SGD"),
                     AccountValue(LIVE, "CashBalance", "1015", "BASE"),
                     AccountValue("U0000002", "CashBalance", "5", "USD")]
        await connected(c)
        assert await c.get_account() == "ACCOUNT"
        assert seen["at"] == ib.now and str(seen["usd"]) == "1000.5"
        assert seen["unsettled"] == "x"   # not passed: risk's schedule + ledger evidence own it (no double count)
        assert all(r.account == LIVE for r in seen["rows"])
        with pytest.raises(BrokerError, match="not proven complete"):   # unknown is never zero
            c.cash_by_currency()
        cfg = await c.get_account_config()
        assert cfg.no_shorting and cfg.fractional_trading is False
        with pytest.raises(BrokerError):
            await c.set_account_config(no_shorting=True)
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ calendar


def test_calendar_thanksgiving_week():
    days = {d.date: d for d in cal.calendar_days(date(2026, 11, 23), date(2026, 11, 29))}
    assert date(2026, 11, 26) not in days
    assert days[date(2026, 11, 27)].close == "13:00" and days[date(2026, 11, 25)].close == "16:00"
    assert sorted(days) == [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27)]
    with pytest.raises(BrokerError):
        cal.calendar_days(date(2029, 1, 1), date(2029, 1, 3))


def test_clock_and_liquid_hours_cross_check():
    wed_evening = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)
    clk = cal.market_clock(wed_evening)
    assert not clk.is_open
    assert clk.next_open == datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc)
    assert clk.next_close == datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    fri_noon = cal.market_clock(datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc))
    assert fri_noon.is_open and fri_noon.next_close == datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    ok = "20261126:CLOSED;20261127:0930-20261127:1300"
    assert cal.check_liquid_hours(ok, "US/Eastern") == []
    bad = "20261126:0930-20261126:1600;20261127:0930-20261127:1600"
    assert len(cal.check_liquid_hours(bad, "US/Eastern")) == 2

    async def go():
        ib, c = make()
        await connected(c)
        ib.now = wed_evening
        assert (await c.get_clock()).next_open == clk.next_open
        ib.liquid_hours = ok
        assert await c.check_liquid_hours() == []
        await c.aclose()
        with pytest.raises(BrokerError):
            await c.get_clock()
    run(go())


def test_manual_fill_with_our_prefix_is_foreign_and_seen_without_an_event():
    """Origin comes from the id map, never an orderRef prefix; a fill that arrived with no
    execDetails event (TWS/mobile, missed event) is still found by get_activities, and the
    first call connects lazily."""
    async def go():
        ib, c = make()
        ex = Execution(execId="0009.01", acctNumber=LIVE, shares=2, price=10.0, permId=777,
                       clientId=0, orderId=0, orderRef="sa-typed-in-tws")
        ib.executions.append(Fill(stock("ZZZ"), ex))
        acts = await c.get_activities()  # no connect() awaited first
        assert len(acts) == 1 and acts[0]["foreign"]
        assert acts[0]["client_order_id"] == "foreign:sa-typed-in-tws"
        await c.aclose()
    run(go())


def test_gateway_health_marker_states(tmp_path):
    """status=ready, mode=write_enabled, settings=verified_by_operator, each fresh, is ok;
    a fresh negative token is an operator stop; stale/missing is degraded; anything else
    (malformed, group-writable, future-dated, wrong owner on the /run path) is invalid."""
    import os

    from stock_agent.ibkr.gateway_marker import marker_problem, marker_state

    path = write_marker(tmp_path)
    assert marker_problem(path, strict=False) is None and marker_state(path, strict=False).ok
    assert marker_state(write_marker(tmp_path, mode="read_only\n"), strict=False).kind == "stop"
    assert marker_state(write_marker(tmp_path, settings="unverified\n"), strict=False).kind == "unverified"
    assert marker_state(write_marker(tmp_path, mode="write_enabled \n"), strict=False).kind == "invalid"
    assert marker_state(write_marker(tmp_path, mode="write_enabled"), strict=False).kind == "invalid"
    write_marker(tmp_path)
    old = os.stat(path).st_mtime - 600
    os.utime(tmp_path / "settings", (old, old))
    st = marker_state(path, strict=False)
    assert st.kind == "degraded" and "stale" in st.reason
    write_marker(tmp_path)
    future = os.stat(path).st_mtime + 600
    os.utime(tmp_path / "status", (future, future))
    assert marker_state(path, strict=False).kind == "invalid"
    write_marker(tmp_path)
    (tmp_path / "status").unlink()
    assert marker_state(path, strict=False).kind == "degraded"
    write_marker(tmp_path)
    (tmp_path / "mode").chmod(0o666)
    assert marker_state(path, strict=False).kind == "invalid"
    write_marker(tmp_path)
    assert marker_state(path, strict=True).kind == "invalid"  # not owned by ibkr-health here
    assert marker_state(None).kind == "invalid"
    assert IbkrSettings.from_config(None, {"IBKR_GATEWAY_MODE_FILE": path}).gateway_mode_file == path
    assert IbkrSettings.from_config(None, {}).gateway_mode_file == "/run/ibkr-gateway-health/mode"


def _stale(d, name="status"):
    import os

    old = os.stat(d / name).st_mtime - 600
    os.utime(d / name, (old, old))


def _own_shares(ib, c, qty, *, foreign=0):
    """The bot bought `qty` (journalled); a TWS trade added `foreign` more."""
    async def go():
        o = await c.submit_order(req(qty=qty, client_order_id="sa-own-buy"))
        t = ib._trades[-1]
        ib.fill(t, qty, 50.0, "0100.01")
        if foreign:
            ex = Execution(execId="0101.01", acctNumber=LIVE, shares=foreign, price=50.0, permId=4242,
                           clientId=0, orderId=0, orderRef="")
            ib.executions.append(Fill(stock(), ex))
        ib.positions = [Position(LIVE, stock(), qty + foreign, 50.0)]
        return o
    return go()


def sell(qty, cid="sa-exit-1", typ="limit", **kw):
    return req(side="sell", qty=qty, position_intent="sell_to_close", client_order_id=cid, type=typ,
               limit_price=49.0 if typ == "limit" else None, stop_price=40.0 if typ == "stop" else None, **kw)


def test_marker_split_degraded_allows_only_risk_reducing(tmp_path):
    """Lead ruling: markers valid on this generation, then stale -> exits/stops of the bot's
    own shares and cancels of our own orders go through with ONE critical alert; opens and
    oversized sells are refused."""
    async def go():
        ib, c = make()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        await connected(c)
        await _own_shares(ib, c, 3, foreign=5)
        assert c.session.health()["marker_latched"]
        _stale(tmp_path)
        assert not c.writable and "stale" in c.write_reason and c.exits_writable
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=1, client_order_id="sa-open-2"))      # opening: refused
        with pytest.raises(BrokerError):
            await c.submit_order(sell(4, cid="sa-too-big"))                    # > own 3 (5 are foreign)
        n = len(ib._trades)
        stop = await c.submit_order(sell(3, cid="sa-stop-1", typ="stop", time_in_force="gtc"))
        assert len(ib._trades) == n + 1 and stop.client_order_id == "sa-stop-1"
        with pytest.raises(BrokerError):
            await c.submit_order(sell(1, cid="sa-exit-extra"))                 # own 3 already under a stop
        await c.cancel_order(stop.id)                                          # cancel own: allowed
        stale = [a for a in alerts if "not reporting" in a[1]]
        assert len(stale) == 1 and stale[0][0] == "critical"
        # the 5 TWS shares are foreign activity under exclusive mode (lead, F6/R3)
        assert {a[1] for a in alerts if a not in stale} <= {"IBKR foreign activity", "IBKR account not proven"}
        await c.aclose()
    run(go())


def test_marker_split_fresh_read_only_blocks_exits_too(tmp_path):
    async def go():
        ib, c = make()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        await connected(c)
        await _own_shares(ib, c, 2)
        write_marker(tmp_path, mode="read_only\n")
        n = len(ib._trades)
        with pytest.raises(BrokerError):
            await c.submit_order(sell(2, cid="sa-exit-ro"))
        assert len(ib._trades) == n
        assert alerts and "exits cannot submit" in alerts[0][1]
        assert c.session.health()["marker"] == "stop" and not c.exits_writable
        await c.aclose()
    run(go())


def test_marker_split_needs_a_latch_on_this_generation(tmp_path):
    """Stale from the start of this connection: nothing was ever proven, so exits are refused."""
    async def go():
        ib, c = make()
        await connected(c)
        await _own_shares(ib, c, 2)
        ib.disconnect()                       # new generation on reconnect
        _stale(tmp_path)
        await connected(c)
        assert c.ready and not c.session.health()["marker_latched"]
        with pytest.raises(BrokerError):
            await c.submit_order(sell(2, cid="sa-exit-nolatch"))
        await c.aclose()
    run(go())


def test_marker_split_invalid_blocks_exits(tmp_path):
    async def go():
        ib, c = make()
        await connected(c)
        await _own_shares(ib, c, 2)
        (tmp_path / "mode").chmod(0o666)
        with pytest.raises(BrokerError):
            await c.submit_order(sell(2, cid="sa-exit-inv"))
        await c.aclose()
    run(go())


def test_marker_split_unverified_after_latch_allows_exits_only(tmp_path):
    """Lead ruling: settings=unverified is not an operator stop. After a valid latch it
    blocks opens, still lets exits go, and alerts once; with no latch it blocks all."""
    async def go():
        ib, c = make()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        await connected(c)
        await _own_shares(ib, c, 2)
        write_marker(tmp_path, settings="unverified\n")
        assert not c.writable and c.exits_writable
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=1, client_order_id="sa-open-u"))
        o = await c.submit_order(sell(2, cid="sa-exit-u"))
        assert o.client_order_id == "sa-exit-u"
        assert len(alerts) == 1 and "no longer verified" in alerts[0][2]
        ib.disconnect()
        await connected(c)                         # new generation, still unverified: no latch
        assert not c.exits_writable
        with pytest.raises(BrokerError):
            await c.submit_order(sell(1, cid="sa-exit-u2"))
        await c.aclose()
    run(go())


def test_combo_order_view_carries_leg_fills():
    """A terminal mleg view lists each leg's fills (options read_fill needs order.legs)."""
    from stock_agent.ibkr.ib_types import ComboLeg, Order
    from stock_agent.ibkr.mapping import OWN, to_broker_order
    from tests.ibkr_mini_fake import OrderStatus, Trade

    bag = Contract(secType="BAG", symbol="SPYX", comboLegs=[ComboLeg(conId=11, ratio=1), ComboLeg(conId=12, ratio=1)])
    leg1 = Contract(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00050000", conId=11)
    leg2 = Contract(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00055000", conId=12)
    o = Order(action="BUY", totalQuantity=2, orderType="LMT", lmtPrice=1.0, orderRef="sa-mleg-1", permId=55,
              clientId=17, orderId=9)
    t = Trade(bag, o, OrderStatus(status="Filled", filled=2, permId=55))
    t.fills = [Fill(bag, Execution(execId="1.1", side="BOT", shares=2, price=1.0)),
               Fill(leg1, Execution(execId="1.2", side="BOT", shares=2, price=3.0)),
               Fill(leg2, Execution(execId="1.3", side="SLD", shares=1, price=2.0)),
               Fill(leg2, Execution(execId="1.4", side="SLD", shares=1, price=2.2))]
    v = to_broker_order(t, origin=OWN)
    legs = {lg.ratio_qty and lg.side: lg for lg in v.legs}
    assert v.order_class == "mleg" and len(v.legs) == 2
    assert legs["buy"].filled_qty == 2 and legs["buy"].filled_avg_price == 3.0
    assert legs["sell"].filled_qty == 2 and abs(legs["sell"].filled_avg_price - 2.1) < 1e-9


def test_lookup_after_midnight_uses_the_recorded_qty():
    async def go():
        ib, c = make()
        await connected(c)
        await c.submit_order(req(qty=3, client_order_id="sa-mid-1"))
        t = ib._trades[-1]
        ib.fill(t, 3, 50.0, "0200.01")
        ib._trades.clear()                    # gateway no longer serves the order
        ib.executions.clear()
        o = await c.get_order_by_client_id("sa-mid-1")
        assert o.status == "filled" and o.qty == 3 and o.filled_qty == 3
        await c.aclose()
    run(go())


def test_accrued_cash_and_dividend_are_exposed():
    async def go():
        ib, c = make()
        c._account_mapper = lambda rows, **kw: "ACCOUNT"
        await connected(c)
        ib.values += [AccountValue(LIVE, "AccruedCash", "-1.25", "USD"),
                      AccountValue(LIVE, "AccruedDividend", "3.50", "USD"),
                      AccountValue(LIVE, "AccruedCash", "9", "SGD")]
        await c.get_account()                 # rows come from the last proven account read
        got = c.accrued_usd()
        assert str(got["AccruedCash"]) == "-1.25" and str(got["AccruedDividend"]) == "3.50"
        await c.aclose()
    run(go())


def test_closing_a_bot_spread_is_risk_reducing_while_stale(tmp_path):
    """B3: an mleg body whose legs all close the bot's own option positions passes the
    split gate while markers are stale after a latch; an opening body does not."""
    from stock_agent.ibkr.ib_types import Contract as C

    long_c = C(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00050000", conId=21)
    short_c = C(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00055000", conId=22)

    class Desk:
        def __init__(self):
            self.calls = []

        async def submit_raw_order(self, body, *, risk_reducing=False):
            self.calls.append((body["client_order_id"], risk_reducing))
            return None

    async def go():
        ib, c = make()
        desk = Desk()
        c.attach_options(desk)
        await connected(c)
        c.orders.record_intent("sa-spread-open", client_id=17, submitted_at=datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc))
        c.orders.record_ids("sa-spread-open", order_id=7, perm_id=777)
        for eid, con, side in (("0300.01", long_c, "BOT"), ("0301.01", short_c, "SLD")):
            ib.executions.append(Fill(con, Execution(execId=eid, acctNumber=LIVE, side=side, shares=1, price=1.0,
                                                    permId=777, clientId=17, orderId=7,
                                                    orderRef="sa-spread-open")))
        ib.positions = [Position(LIVE, long_c, 1, 1.0), Position(LIVE, short_c, -1, 1.0)]
        await c.get_activities()                    # journal the leg fills
        _stale(tmp_path)
        close = {"order_class": "mleg", "qty": "1", "client_order_id": "sa-spread-close", "type": "limit",
                 "limit_price": "-0.5", "legs": [
                     {"symbol": "SPYX261218C00050000", "side": "sell", "ratio_qty": "1",
                      "position_intent": "sell_to_close"},
                     {"symbol": "SPYX261218C00055000", "side": "buy", "ratio_qty": "1",
                      "position_intent": "buy_to_close"}]}
        await c.submit_raw_order(close)
        assert desk.calls == [("sa-spread-close", True)]
        too_big = {**close, "qty": "2", "client_order_id": "sa-spread-close-2"}
        with pytest.raises(BrokerError):
            await c.submit_raw_order(too_big)
        opening = {**close, "client_order_id": "sa-spread-open-2", "legs": [
            {**close["legs"][0], "side": "buy", "position_intent": "buy_to_open"},
            {**close["legs"][1], "side": "sell", "position_intent": "sell_to_open"}]}
        with pytest.raises(BrokerError):
            await c.submit_raw_order(opening)
        await c.aclose()
    run(go())


def test_pending_id_resolves_after_perm_id_and_202_cancel():
    """B4: an order handed out as pending:<cid>:<oid> (ack timed out) later gets a permId;
    the id map learns it, and error 202's local 'Cancelled' is confirmed by a server
    re-read on the same pending id, so wait_terminal returns canceled."""
    from tests.ibkr_mini_fake import LogEntry

    async def go():
        ib, c = make()
        await connected(c)
        ib.ack = ""
        with pytest.raises(BrokerError) as e:
            await c.submit_order(req(client_order_id="sa-pend"))
        assert e.value.uncertain
        t = ib.trades()[-1]
        pid = f"pending:{t.order.clientId}:{t.order.orderId}"
        assert (await c.get_order(pid)).id == pid
        t.order.permId = t.orderStatus.permId = 4242          # late ack
        t.orderStatus.status = "PreSubmitted"
        t.log.append(LogEntry(ib.now, "PreSubmitted"))
        assert (await c.get_order(pid)).status == "accepted"
        assert c.orders.lookup("sa-pend").perm_id == 4242
        t.orderStatus.status = "Cancelled"                      # ib_async's local write for error 202
        t.log.append(LogEntry(ib.now, "Cancelled", "Order Canceled - reason:", 202))
        assert (await c.wait_terminal(pid, timeout_s=0.05, poll_s=0.01)).status == "canceled"
        await c.aclose()
    run(go())
