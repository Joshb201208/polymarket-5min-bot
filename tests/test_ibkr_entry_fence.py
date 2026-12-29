"""Lead rulings F6 and M1-M5 (3 Dec 2026): the staged, durable entry budget, the
serialised reduction check, the pinned stage 1 ticket, the durable stage, the replace
cost and options off below stage 3.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import time
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.entry_fence import FenceOrder, FenceRefused
from stock_agent.ibkr.ib_types import Contract
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.session import IbkrSettings
from tests.ibkr_mini_fake import Position
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, make, own_lot, req, run, stock  # noqa: F401

D = Decimal
AT = datetime(2026, 12, 3, 15, tzinfo=timezone.utc)
DAY1, DAY2, DAY3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


@pytest.fixture
def admitted_test_entry(monkeypatch):
    """Supply item 6's admission result to isolated F6 tests with synthetic stores."""
    monkeypatch.setattr("stock_agent.ibkr.client.broker_hold_reason", lambda *_: None)


def _production_defaults(monkeypatch):
    """Undo the test-suite defaults (conftest): a fresh DB is durable stage 1."""
    monkeypatch.setattr(entry_fence, "STAGE_CAP", getattr(entry_fence.fresh_state, "production_cap", 2))
    monkeypatch.setattr(entry_fence, "fresh_state",
                        getattr(entry_fence.fresh_state, "production", entry_fence.fresh_state))
    monkeypatch.delenv("IBKR_ENTRY_STAGE", raising=False)


SPYX_CON = 1340        # the mini fake's qualified conId for SPYX


def _fo(ref, *, stage=2, cost=1000, day=DAY1, qty=10, buy=True, sec="STK", ccy="USD", **kw):
    kw.setdefault("con_id", SPYX_CON)
    kw.setdefault("primary_exchange", "ARCA")
    kw.setdefault("tif", "DAY")
    kw.setdefault("outside_rth", False)
    return FenceOrder(ref=ref, stage=stage, buy=buy, sec_type=sec, currency=ccy,
                      qty=None if qty is None else D(qty), cost=None if cost is None else D(cost), ny_day=day, **kw)


def _ticket(ib=None, **kw):
    """A stage 1 ticket (P1: no order ref) for the NY session of the clock; not_after is
    the latest allowed, that session's close - 5 min, in UTC."""
    at = ib.now if ib is not None else AT
    day = at.astimezone(entry_fence.session_hours(DAY3)[0].tzinfo).date()
    not_after = (entry_fence.session_hours(day)[1] - timedelta(minutes=5)).astimezone(timezone.utc)
    base = dict(account=LIVE, symbol="SPYX", con_id=str(SPYX_CON), primary_exchange="ARCA", side="BUY", qty="1",
                order_type="LMT", limit="30", max_cost="37.50", tif="DAY", outside_rth="false",
                session=day.isoformat(), not_after=not_after.isoformat())
    base.update(kw)
    return base


def _store(tmp_path, *, stage, name="f.sqlite3"):
    s = SqliteOrderStore(tmp_path / name)
    s.fence_operator(by="operator", at=AT, set_stage=stage)
    return s


async def _client(tmp_path=None, *, stage, durable=None, lot=2):
    """A connected client: config stage `stage`, durable stage `durable` (default the
    same), owning `lot` SPYX the bot bought."""
    ib, c = make()
    if tmp_path is not None:
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow", entry_stage=stage)
    if lot:
        own_lot(c, ib, lot)
    else:
        ib.positions = []
    assert await c.connect()
    await c.get_account()
    await c.entry_stage_action(by="operator", set_stage=durable or stage)
    return ib, c


def _exit(qty=1, cid="sa-exit-1"):
    return req(side="sell", qty=qty, position_intent="sell_to_close", client_order_id=cid)


# ================================================================== M3: the durable stage

@pytest.mark.parametrize("raw,want", [(None, 1), ("", 1), ("1", 1), ("2", 2), ("3", 3), (" 2 ", 2),
                                      ("0", 1), ("4", 1), ("3.0", 1), ("two", 1), (3, 3)])
def test_f6_entry_stage_config_defaults_and_invalid_values_are_stage_1(raw, want):
    assert entry_fence.entry_stage(raw) == want
    env = {} if raw is None else {"IBKR_ENTRY_STAGE": str(raw)}
    assert IbkrSettings.from_config(None, env).entry_stage == want
    assert IbkrSettings().entry_stage == 1


@pytest.mark.parametrize("raw", [None, "", "0", "9", "two", "3.0", "3"])
def test_m3_production_config_and_a_fresh_db_are_stage_1_with_no_ticket(monkeypatch, raw):
    """Without the test-suite defaults: the production path (boot Settings -> IbkrClient,
    fresh state DB) is stage 1, even when IBKR_ENTRY_STAGE says 3, and with no ticket."""
    import os

    from stock_agent.config import load_settings
    from stock_agent.ibkr.client import IbkrClient
    from tests.ibkr_mini_fake import MiniIB

    _production_defaults(monkeypatch)
    if raw is not None:
        monkeypatch.setenv("IBKR_ENTRY_STAGE", raw)
    assert os.environ.get("IBKR_ENTRY_STAGE") == raw
    cfg = load_settings()
    assert IbkrSettings.from_config(cfg).entry_stage == (3 if raw == "3" else 1)
    c = IbkrClient(config=cfg, ib=MiniIB((LIVE,)))
    assert c._stage() == 1 and c.orders.fence_state()["ticket"] is None


def test_m3_a_fresh_db_sends_nothing_until_an_operator_ticket(monkeypatch):
    _production_defaults(monkeypatch)

    async def go():
        ib, c = make()                       # the helper's config says stage 3
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow")
        assert await c.connect()
        await c.get_account()
        with pytest.raises(BrokerError, match="ordinary openings are disabled"):     # P2
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-probe-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


@pytest.mark.parametrize("config,durable,want", [(3, 2, 2), (3, 1, 1), (2, 3, 2), (1, 3, 1), (2, 2, 2)])
def test_m3_config_can_only_lower_the_durable_stage(config, durable, want):
    state = entry_fence.operator_action(entry_fence.fresh_state(), set_stage=durable)
    assert entry_fence.effective_stage(state, config) == want


def test_m3_config_3_over_durable_2_keeps_the_stage_2_caps():
    async def go():
        ib, c = await _client(stage=3, durable=2)
        with pytest.raises(BrokerError, match="per-order cap of 1500"):
            await c.submit_order(req(qty=30, limit_price=50.0, client_order_id="sa-big-1"))
        assert ib.placed == [] and c._stage() == 2
        await c.aclose()
    run(go())


def test_m3_an_unreadable_stage_means_stage_1_and_no_sends(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3)
        c.orders._db.execute("UPDATE entry_fence SET state='{bad' WHERE id=1")
        assert c._stage() == 1
        with pytest.raises(BrokerError, match="budget not saved|rollback check failed"):
            await c.submit_order(req(qty=1, client_order_id="sa-bad-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_m3_a_stage_change_revokes_an_unused_ticket_and_2_to_1_never_rearms(tmp_path):
    s = _store(tmp_path, stage=1)
    s.fence_operator(by="operator", at=AT, approve_probe=_ticket())
    s.fence_operator(by="operator", at=AT, resubmit_off=True)
    assert s.fence_state()["ticket"] is not None
    s.fence_operator(by="operator", at=AT, set_stage=2)
    s.fence_operator(by="operator", at=AT, set_stage=1)
    assert s.fence_state()["ticket"] is None
    with pytest.raises(FenceRefused, match="needs an operator-approved probe ticket"):
        s.consume_probe(_fo("sa-probe-0000000000a1", stage=1, cost=31, qty=1, day=DAY3, account=LIVE,
                            symbol="SPYX", order_type="LMT", limit=D(30), at=AT, probe=True),
                        lane=entry_fence.PROBE_LANE, client_id=7, submitted_at=AT, qty=1.0, at=AT,
                        ticket_rev=s.fence_state()["ticket_rev"])
    assert s.lookup("sa-probe-0000000000a1") is None


def test_m3_stage_3_still_records_every_debit(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3)
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-s3-1"))   # 5000 + fees
        assert len(ib.placed) == 1
        st = c.orders.fence_state()
        assert st["cum_usd"] > D(5000) and st["day_usd"] == st["cum_usd"]
        rows = c.orders._db.execute("SELECT client_order_id, stage FROM entry_fence_log").fetchall()
        assert ("sa-s3-1", 3) in rows
        await c.aclose()
    run(go())


def test_m3_stage_actions_are_logged_with_who_and_need_a_name(tmp_path):
    s = _store(tmp_path, stage=2)
    with pytest.raises(ValueError):
        s.fence_operator(by="", at=AT, set_stage=3)
    with pytest.raises(ValueError):
        s.fence_operator(by="operator", at=AT, set_stage=4)
    rows = s._db.execute("SELECT client_order_id, at FROM entry_fence_log").fetchall()
    assert rows == [("operator operator", AT.isoformat())]


# ================================================================== M2: the stage 1 ticket

def _pq(ib, ask=30.0):
    """A fresh live book on the configured feed for the probe (P2, lead ruling)."""
    async def get(sym):
        return SimpleNamespace(symbol=sym, bid=ask - 0.1, ask=ask, as_of=ib.now, source="alpaca_iex_book",
                               ask_size=100)
    return get


async def _send(c, quote):
    """What ExecutionEngine.run_ibkr_probe does with the adapter: prepare, the one submit
    through submit_order, then drop the lane."""
    prep = await c.prepare_probe(quote=quote)
    if prep["req"] is None:
        return {"sent": False, "reason": prep["reason"], "ref": None}
    try:
        await c.submit_order(prep["req"])
    finally:
        c.drop_probe_lane(prep["ref"])
    return {"sent": True, "reason": prep["reason"], "ref": prep["ref"]}


def test_m2_stage_1_sends_exactly_the_pinned_ticket_once_even_across_a_restart(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=1)
        await c.entry_stage_action(by="operator", approve_probe=_ticket(ib))
        await c.entry_stage_action(by="operator", resubmit_off=True)
        # P2: no caller-built order opens at stage 1, whatever its ref, symbol, limit or size
        for bad in (req(symbol="OTHER", qty=1, limit_price=30.0, client_order_id="sa-probe-a"),
                    req(qty=1, limit_price=30.0, client_order_id="sa-probe-0000000000a1"),
                    req(qty=1, limit_price=31.0, client_order_id="sa-probe-b"),
                    req(qty=2, limit_price=15.0, client_order_id="sa-probe-c")):
            with pytest.raises(BrokerError, match="stage 1"):
                await c.submit_order(bad)
        assert ib.placed == []
        assert not (await _send(c, _pq(ib, ask=30.01)))["sent"]      # above the ticket limit
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is not None
        got = await _send(c, _pq(ib))
        assert got["sent"] and len(ib.placed) == 1 and c.orders.fence_state()["ticket"] is None
        await c.aclose()
        ib2, c2 = await _client(tmp_path, stage=1)                   # restart, same state DB
        assert not (await _send(c2, _pq(ib2)))["sent"]
        with pytest.raises(BrokerError, match="stage 1"):
            await c2.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-probe-2"))
        assert ib2.placed == []
        # risk on 335cbf1 (1): after a restart with the probe consumed, EVERY write is held for
        # the staffed broker route (exits and own cancels too); the fence itself never blocks exits
        with pytest.raises(BrokerError, match="own cancels too"):
            await c2.submit_order(_exit())
        assert ib2.placed == []
        await c2.aclose()
    run(go())


def test_m2_an_off_session_other_account_or_over_cost_send_is_refused():
    o = _fo("sa-probe-0000000000a1", stage=1, cost=31, qty=1, day=DAY3, account=LIVE, symbol="SPYX",
            order_type="LMT", limit=D(30), at=AT, probe=True)
    close = entry_fence.session_hours(DAY3)[1]
    for order, ticket, why in (
            (dataclasses.replace(o, at=close), _ticket(), "session"),                 # after the close
            (dataclasses.replace(o, at=close - timedelta(minutes=5)), _ticket(), "not_after"),  # P1
            (dataclasses.replace(o, primary_exchange="NASDAQ"), _ticket(), "primary exchange"),
            (dataclasses.replace(o, at=close - timedelta(hours=7)), _ticket(), "session"),  # before the open
            (o, _ticket(account="U0000002"), "account"), (o, _ticket(max_cost="30"), "all-in"),
            (dataclasses.replace(o, con_id=999), _ticket(), "conId"),
            (dataclasses.replace(o, tif="GTC"), _ticket(), "tif"),                   # risk 4: a GTC probe
            (dataclasses.replace(o, outside_rth=True), _ticket(), "outsideRth")):
        st = entry_fence.operator_action(entry_fence.operator_action(entry_fence.fresh_state(), set_stage=1),
                                         approve_probe=ticket)
        with pytest.raises(FenceRefused, match=why):
            entry_fence.apply(st, order)
    st = entry_fence.operator_action(entry_fence.operator_action(entry_fence.fresh_state(), set_stage=1),
                                     approve_probe=_ticket())
    new = entry_fence.apply(st, o)
    assert new["ticket"] is None and new["probe_used"] and new["cum_usd"] == D(31)


def test_m10a_a_not_after_outside_open_plus_5_to_close_minus_5_is_refused_at_store_and_at_send():
    """Risk 4 / P1: not_after (UTC) must satisfy open + 5 min < not_after <= close - 5 min;
    a forced-in late not_after still never sends at or after close - 5 (the window check)."""
    opens, close = entry_fence.session_hours(DAY3)
    for bad in (close - timedelta(minutes=4), close, opens + timedelta(minutes=5), opens):
        with pytest.raises(ValueError, match="not_after"):
            entry_fence.operator_action(entry_fence.fresh_state(),
                                        approve_probe=_ticket(not_after=bad.astimezone(timezone.utc).isoformat()))
    st = entry_fence.operator_action(entry_fence.fresh_state(), set_stage=1)
    st = dict(st, ticket=dict(_ticket(), not_after=close.astimezone(timezone.utc).isoformat()))   # forced
    o = _fo("sa-probe-0000000000a1", stage=1, cost=31, qty=1, day=DAY3, account=LIVE, symbol="SPYX",
            order_type="LMT", limit=D(30), at=close - timedelta(minutes=4), probe=True)
    with pytest.raises((FenceRefused, ValueError)):
        entry_fence.apply(entry_fence.load(entry_fence.dump(st)), o)


@pytest.mark.parametrize("bad", [dict(max_cost="37.51"), dict(qty=2), dict(side="SELL"), dict(order_type="MKT"),
                                 dict(not_after="2026-12-03T20:00:00"), dict(not_after="2026-12-03T15:00:00-05:00"),
                                 dict(not_after=""), dict(ref="sa-probe-1"), dict(extra="x"),
                                 dict(primary_exchange="LSE"), dict(primary_exchange=""),
                                 dict(tif="GTC"), dict(outside_rth="true"), dict(con_id="0"), dict(con_id="x"),
                                 dict(session="2026-12-05"), dict(session="2026-12-25")])
def test_m2_an_invalid_ticket_cannot_be_stored(bad):
    with pytest.raises(ValueError):
        entry_fence.operator_action(entry_fence.fresh_state(), approve_probe=_ticket(**bad))


@pytest.mark.parametrize("stage", [1, 2])
def test_m10_stage_1_2_refuse_a_non_us_primary_listing(stage):
    """Risk 4: STK/USD/SMART qualified with primaryExchange=LSE was accepted at stage 2."""
    st = entry_fence.operator_action(entry_fence.fresh_state(), set_stage=stage)
    if stage == 1:
        st = entry_fence.operator_action(st, approve_probe=_ticket())
    o = _fo("sa-probe-0000000000a1", stage=stage, cost=31, qty=1, day=DAY3, account=LIVE, symbol="SPYX",
            order_type="LMT", limit=D(30), at=AT, primary_exchange="LSE", probe=stage == 1)
    with pytest.raises(FenceRefused, match="US-listed stocks only"):
        entry_fence.apply(st, o)
    with pytest.raises(FenceRefused, match="US-listed stocks only"):
        entry_fence.apply(st, dataclasses.replace(o, primary_exchange="ARCA", con_id=None))
    ok = dataclasses.replace(o, primary_exchange="ARCA" if stage == 1 else "NASDAQ")   # stage 1: the ticket's
    assert entry_fence.apply(st, ok)["cum_usd"] == D(31)


def test_m10_the_client_refuses_an_lse_listing_at_stage_2():
    async def go():
        ib, c = await _client(stage=2)
        real = ib.qualifyContractsAsync

        async def lse(*cs):
            out = await real(*cs)
            for x in out:
                x.primaryExchange = "LSE"
            return out
        ib.qualifyContractsAsync = lse
        c._contracts.clear()
        with pytest.raises(BrokerError, match="US-listed stocks only"):
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-lse-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


# ================================================================== M1: sells are reductions only

def _barrier_qualify(ib, n):
    """Every caller waits (up to 0.2 s) at contract qualification for the other n-1:
    risk's repro of overlapping sends."""
    real, arrived, gate = ib.qualifyContractsAsync, [], asyncio.Event()

    async def qualify(*cs):
        arrived.append(1)
        if len(arrived) >= n:
            gate.set()
        try:
            await asyncio.wait_for(gate.wait(), 0.2)
        except asyncio.TimeoutError:
            pass
        return await real(*cs)
    ib.qualifyContractsAsync = qualify


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_m1_concurrent_sells_of_the_same_lot_send_exactly_one(stage):
    async def go():
        ib, c = await _client(stage=stage, lot=29)
        c._contracts.clear()
        _barrier_qualify(ib, 3)
        got = await asyncio.gather(*(c.submit_order(_exit(qty=29, cid=f"sa-exit-{i}")) for i in range(3)),
                                   return_exceptions=True)
        assert len(ib.placed) == 1
        assert sum(isinstance(g, BrokerError) and "one live SELL per contract" in g.message for g in got) == 2
        await c.aclose()
    run(go())


def test_m1_a_sell_beyond_our_own_shares_is_refused_at_stage_3_and_latches_foreign(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3, lot=2)
        ib.positions = [Position(LIVE, stock(), 5, 40.0)]              # 3 more IBKR shares, not ours
        with pytest.raises(BrokerError, match="opening short"):
            await c.submit_order(_exit(qty=3, cid="sa-exit-3"))
        assert ib.placed == [] and c.orders.foreign_open()
        await c.submit_order(_exit(qty=2, cid="sa-exit-2"))            # our own 2 still exit
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_m8_an_ack_lost_sell_is_not_sent_again_after_a_restart(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3, lot=2)
        ib.ack = ""                                                   # the gateway never answers
        with pytest.raises(BrokerError):
            await c.submit_order(_exit(qty=2, cid="sa-exit-lost"))
        assert len(ib.placed) == 1
        await c.aclose()
        ib2, c2 = await _client(tmp_path, stage=3, lot=2)             # IBKR shows nothing open
        with pytest.raises(BrokerError, match="one live SELL per contract"):   # absence is no proof
            await c2.submit_order(_exit(qty=2, cid="sa-exit-again"))
        assert ib2.placed == []
        with pytest.raises(ValueError, match="resolve_sell"):          # W2: no say-so release of a SELL
            c2.clear_intents(by="operator", client_order_id="sa-exit-lost")
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c2.submit_order(_exit(qty=2, cid="sa-exit-again"))
        assert ib2.placed == []
        await c2.aclose()
    run(go())


def test_m8_a_sell_reservation_write_failure_means_no_send():
    async def go():
        ib, c = await _client(stage=3, lot=2)

        def broken(*a, **k):
            raise OSError("disk full")
        c.orders.record_send = broken
        with pytest.raises(BrokerError, match="sell reservation not saved"):
            await c.submit_order(_exit())
        assert ib.placed == []
        await c.aclose()
    run(go())


def _trigger_fail(store, ref):
    """The id-map insert for `ref` fails inside SQLite (a locked or broken write)."""
    store._db.execute(f"CREATE TRIGGER fail_{ref.replace('-', '_')} BEFORE INSERT ON orders "
                      f"WHEN NEW.client_order_id = '{ref}' BEGIN SELECT RAISE(ABORT, 'database is locked'); END")


def test_s5_a_known_not_sent_sell_leaves_no_phantom_reservation(tmp_path):
    """Risk 5: the id-map insert failed after the sell reservation was saved, so the
    never-sent sell kept the whole lot reserved and blocked the protective exit."""
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=2)
        _trigger_fail(c.orders, "sa-exit-x")
        with pytest.raises(BrokerError, match="not sent"):
            await c.submit_order(_exit(qty=2, cid="sa-exit-x"))
        assert ib.placed == [] and c.orders.open_sell_intents() == {}
        await c.submit_order(_exit(qty=2, cid="sa-exit-y"))           # the exit still goes
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def _sell_29(stage=2):
    async def go():
        ib, c = await _client(stage=stage, lot=29)
        await c.submit_order(_exit(qty=29, cid="sa-exit-29"))
        assert len(ib.placed) == 1
        return ib, c, ib._trades[-1]
    return go()


@pytest.mark.parametrize("stage", [1, 2])
def test_m7_risk_1a_no_modify_below_stage_3_and_no_second_sell(stage):
    """Risk 1(a): replace SELL 29 down to 1 (local total 1, broker remaining 29), then a
    new SELL 28 reached the socket: a 28-share short if the old 29 still fills."""
    async def go():
        ib, c, t = await _sell_29(stage)
        with pytest.raises(BrokerError, match="order modification is off below stage 3"):
            await c.replace_order(str(t.order.permId), qty=1)
        assert t.order.totalQuantity == 29 and len(ib.placed) == 1
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=28, cid="sa-exit-28"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_m8_risk_1b_a_filled_status_before_the_executions_releases_nothing():
    """Risk 1(b): orderStatus filled=28/remaining=1 before execDetails and positions:
    a new SELL 28 was sized against the stale 29."""
    async def go():
        ib, c, t = await _sell_29()
        t.orderStatus.filled, t.orderStatus.remaining = 28, 1        # status only, no executions yet
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=28, cid="sa-exit-28"))
        ib.status(t, "Cancelled", 28)                  # raw broker terminal, 28 unjournaled
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=1, cid="sa-exit-1b"))
        assert len(ib.placed) == 1
        t.orderStatus.filled, t.orderStatus.remaining, t.orderStatus.status = 0, 29, "Submitted"
        ib.fill(t, 28, 50.0, "0000ex.28")                              # the executions arrive
        ib.status(t, "Cancelled")
        ib.positions = [Position(LIVE, stock(), 1, 40.0)]
        with pytest.raises(BrokerError, match="opening short"):        # released; sized by the fresh 1
            await c.submit_order(_exit(qty=2, cid="sa-exit-2b"))
        await c.submit_order(_exit(qty=1, cid="sa-exit-1c"))
        assert len(ib.placed) == 2
        await c.aclose()
    run(go())


def test_m8_risk_1c_a_local_cancelled_after_an_error_is_no_terminal_proof():
    """Risk 1(c): modify error 105 made ib_async write Cancelled locally while the
    original SELL 29 was still live; a new SELL 29 reached the socket (29-share short)."""
    async def go():
        ib, c, t = await _sell_29()
        await c.get_account()                                          # a refresh sees it open
        t.log.append(SimpleNamespace(time=ib.now, status="Cancelled", message="modify refused", errorCode=105))
        t.orderStatus.status = "Cancelled"                             # ib_async's local overwrite
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=29, cid="sa-exit-29b"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_m8_a_broker_confirmed_cancel_with_zero_fill_releases_after_a_fresh_positions_read():
    async def go():
        ib, c, t = await _sell_29()
        reads = []
        real = ib.reqPositionsAsync

        async def counted():
            reads.append(1)
            return await real()
        ib.reqPositionsAsync = counted
        await c.cancel_order(str(t.order.permId))                     # the broker says Cancelled
        n = len(reads)
        await c.submit_order(_exit(qty=29, cid="sa-exit-29c"))
        assert len(ib.placed) == 2 and len(reads) > n
        assert set(c.orders.open_sell_intents()) == {"sa-exit-29c"}
        await c.aclose()
    run(go())


# ================================================================== M7: no modify below stage 3

@pytest.mark.parametrize("stage", [1, 2])
def test_m7_risk_3_a_buy_replace_is_refused_below_stage_3(stage, admitted_test_entry):
    """Risk 3: BUY 1 replaced to 29 freed its R2 reservation by the open-order ref."""
    async def go():
        ib, c = await _client(stage=2, lot=0)
        o = await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-buy-1"))
        if stage == 1:
            c.orders.fence_operator(by="operator", at=AT, set_stage=1)
        before = c.orders.fence_state()["cum_usd"]
        with pytest.raises(BrokerError, match="order modification is off below stage 3"):
            await c.replace_order(o.id, qty=29)
        assert len(ib.placed) == 1 and ib._trades[-1].order.totalQuantity == 1
        assert c.orders.fence_state()["cum_usd"] == before
        await c.aclose()
    run(go())


# ================================================================== M4: replace is charged as sent

def test_m4_replace_is_charged_from_the_rounded_fields_sent():
    """Stage 3 only now (M7). The fence charge comes from the rounded price sent."""
    from stock_agent.ibkr.client import IbkrClient

    async def go():
        ib, c = await _client(stage=3, lot=0)
        o = await c.submit_order(req(qty=3, limit_price=10.0, client_order_id="sa-rep-1"))
        c.skip += 6
        await c.get_account()
        before = c.orders.fence_state()["cum_usd"]
        await c.replace_order(o.id, limit_price=494.245)
        sent = ib._trades[-1].order.lmtPrice
        assert sent == 494.25
        assert c.orders.fence_state()["cum_usd"] - before == IbkrClient._buy_cost(3, D("494.25"))
        await c.aclose()
    run(go())


# ================================================================== M9: option inventory

def _own_option_buy(c, ib, ref="sa-opt-1", status="Submitted"):
    """A bot-owned option BUY sent earlier at stage 3, still working."""
    from tests.ibkr_mini_fake import LogEntry, OrderStatus, Trade

    from stock_agent.ibkr.ib_types import Order
    c.orders.record_intent(ref, client_id=c.settings.client_id, submitted_at=ib.now, qty=1, route="SMART")
    c.orders.reserve_intent(ref, D(0), D(0), at=ib.now)
    o = Order(orderId=4000, clientId=c.settings.client_id, permId=0, action="BUY", totalQuantity=1,
              orderType="LMT", lmtPrice=1.0, tif="DAY", orderRef=ref, account=LIVE)
    t = Trade(Contract(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00050000", conId=77), o,
              OrderStatus(4000, status, 0, 1, 0, 0, c.settings.client_id))
    t.log.append(LogEntry(ib.now, status))
    ib._trades.append(t)
    return t


def test_m9_risk_2a_a_downgrade_with_a_working_option_order_is_refused(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3)
        _own_option_buy(c, ib)
        with pytest.raises(BrokerError, match="option position or order"):
            await c.entry_stage_action(by="operator", set_stage=2)
        assert c.orders.fence_state()["stage"] == 3
        c.orders.fence_operator(by="operator", at=AT, set_stage=2)     # forced past the action gate
        with pytest.raises(BrokerError, match="option position or order"):
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-after-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_m9_an_unresolved_option_intent_blocks_stage_1_2_entries_and_the_downgrade(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3)
        t = _own_option_buy(c, ib)
        ib._trades.remove(t)                                           # ack lost: IBKR shows nothing
        with pytest.raises(BrokerError, match="unresolved option intent sa-opt-1"):
            await c.entry_stage_action(by="operator", set_stage=1)
        await c.aclose()
    run(go())


def test_m9_risk_2b_a_stock_buy_replace_after_an_option_position_is_refused(admitted_test_entry):
    async def go():
        ib, c = await _client(stage=2, lot=0)
        o = await c.submit_order(req(qty=10, limit_price=20.0, client_order_id="sa-stk-10"))
        opt = Contract(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00050000", conId=77)
        ib.positions = ib.positions + [Position(LIVE, opt, 1, 100.0)]
        await c.get_account()
        with pytest.raises(BrokerError, match="modification is off below stage 3"):
            await c.replace_order(o.id, limit_price=21.0)
        assert len(ib.placed) == 1 and ib._trades[-1].order.lmtPrice == 20.0
        await c.aclose()
    run(go())


def test_m9_an_unknown_option_inventory_means_no_entry():
    async def go():
        ib, c = await _client(stage=2)

        async def broken():
            raise RuntimeError("socket gone")
        ib.reqAllOpenOrdersAsync = broken
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-unk-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_m9_a_clean_downgrade_is_allowed_and_logged(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=3)
        await c.entry_stage_action(by="operator", set_stage=2)
        assert c.orders.fence_state()["stage"] == 2
        await c.aclose()
    run(go())


# ================================================================== M5: options off below stage 3

@pytest.mark.parametrize("stage", [1, 2])
def test_m5_every_option_write_is_refused_below_stage_3(stage):
    async def go():
        ib, c = await _client(stage=stage)
        calls = []

        async def record(*a, **k):
            calls.append(a)
        c.options = SimpleNamespace(submit_raw_order=record, exercise=record, do_not_exercise=record,
                                    submit_order=record)
        occ = "SPYX261218C00050000"
        for coro in (c.submit_raw_order({"client_order_id": "sa-o-1", "symbol": occ, "qty": "1", "side": "sell",
                                         "position_intent": "sell_to_close"}),
                     c.exercise(occ), c.do_not_exercise(occ),
                     c.submit_order(req(symbol=occ, side="sell", position_intent="sell_to_close",
                                        client_order_id="sa-o-2"))):
            with pytest.raises(BrokerError, match="options are off below stage 3"):
                await coro
        assert calls == [] and ib.placed == []
        await c.aclose()
    run(go())


def test_m5_the_option_write_gate_is_at_the_socket_in_the_options_desk():
    from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options

    async def go():
        ib, c = await _client(stage=2)
        opts = attach_ibkr_options(c)
        assert opts.write_lock is c._write_lock
        with pytest.raises(BrokerError, match="options are off below stage 3"):
            opts.write_gate("exercise")
        sent = []
        ib.exerciseOptions = lambda *a: sent.append(a)
        with pytest.raises(BrokerError, match="options are off below stage 3"):
            await opts.exercise("SPYX261218C00050000")
        with pytest.raises(BrokerError, match="options are off below stage 3"):
            await opts.submit_raw_order({"client_order_id": "sa-o-3", "symbol": "SPYX261218C00050000"},
                                        risk_reducing=True)
        assert sent == [] and ib.placed == []
        await c.aclose()
    run(go())


@pytest.mark.parametrize("stage,refused", [(2, True), (3, False)])
def test_m5_an_option_position_on_the_account_blocks_stock_entries_below_stage_3(stage, refused):
    async def go():
        ib, c = await _client(stage=stage)
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        opt = Contract(secType="OPT", symbol="SPYX", localSymbol="SPYX  261218C00050000", conId=77)
        ib.positions = ib.positions + [Position(LIVE, opt, 1, 100.0)]
        if refused:
            with pytest.raises(BrokerError, match="holds an option position or order"):
                await c.submit_order(req(qty=1, client_order_id="sa-opt-pos"))
            assert ib.placed == [] and [a[1] for a in alerts] == ["IBKR option position below stage 3"]
            await c.submit_order(_exit())                                 # exits still go
            assert len(ib.placed) == 1
        else:
            await c.submit_order(req(qty=1, client_order_id="sa-opt-pos"))
            assert len(ib.placed) == 1
        await c.aclose()
    run(go())


# ================================================================== F6: stage 2 via the client

def test_f6_stage_2_refuses_an_order_over_1500_all_in_and_sends_one_under(admitted_test_entry):
    async def go():
        ib, c = await _client(stage=2)
        with pytest.raises(BrokerError, match="per-order cap of 1500"):
            await c.submit_order(req(qty=30, limit_price=50.0, client_order_id="sa-big-1"))   # 1500 + fees
        assert ib.placed == [] and c.session.permit_spent == 0
        await c.submit_order(req(qty=20, limit_price=50.0, client_order_id="sa-ok-1"))
        assert len(ib.placed) == 1
        assert c.orders.fence_state()["day_usd"] > D(1000)
        await c.aclose()
    run(go())


def test_f6_a_fence_write_failure_means_no_send_and_exits_still_go():
    async def go():
        ib, c = await _client(stage=2)

        def broken(*a, **k):
            raise OSError("disk full")
        c.orders.fence_debit = broken
        with pytest.raises(BrokerError, match="budget not saved"):
            await c.submit_order(req(qty=1, client_order_id="sa-f6-wal"))
        assert ib.placed == [] and "sa-f6-wal" not in c.orders.open_intents()
        await c.submit_order(_exit())
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_f6_an_unknown_ny_day_means_no_send():
    async def go():
        ib, c = await _client(stage=2)
        c.now = lambda: None                                          # clock unreadable
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=1, client_order_id="sa-f6-clock"))
        assert ib.placed == []
        await c.aclose()
    run(go())


# ================================================================== F6: stage 2 counters (durable)

def test_f6_stage_2_day_cap_resets_only_on_a_forward_ny_day(tmp_path):
    s = _store(tmp_path, stage=2)
    for i in range(3):
        s.fence_debit(_fo(f"sa-d1-{i}", cost=1000, day=DAY2), at=AT)
    with pytest.raises(FenceRefused, match="day cap"):
        s.fence_debit(_fo("sa-d1-x", cost=1, day=DAY2), at=AT)
    with pytest.raises(FenceRefused, match="went backwards"):
        s.fence_debit(_fo("sa-d0-x", cost=1, day=DAY1), at=AT)
    s.fence_debit(_fo("sa-d3-0", cost=1000, day=DAY3), at=AT)        # the next NY day
    st = s.fence_state()
    assert st["day"] == DAY3.isoformat() and st["day_usd"] == D(1000) and st["cum_usd"] == D(4000)


def test_f6_stage_2_records_the_cumulative_but_the_daily_cap_replaces_it(tmp_path):
    """Risk ruling 133b1567: the lifetime USD 6,000 cap is replaced at stage 2 by the daily
    cap; the cumulative counter is still recorded for audit."""
    path = tmp_path / "f.sqlite3"
    s = _store(tmp_path, stage=2)
    for i, day in enumerate((DAY1, DAY1, DAY2, DAY2, DAY3)):
        s.fence_debit(_fo(f"sa-c-{i}", cost=1250, day=day), at=AT)    # 6250 > the 6000 cumulative cap
    assert SqliteOrderStore(path).fence_state()["cum_usd"] == D(6250)
    s.fence_debit(_fo("sa-c-5", cost=1250, day=DAY3), at=AT)          # DAY3: 2500 of min(3000, 5000)
    with pytest.raises(FenceRefused, match="day cap"):
        s.fence_debit(_fo("sa-c-6", cost=1250, day=DAY3), at=AT)
    rows = s._db.execute("SELECT client_order_id FROM entry_fence_log").fetchall()
    assert rows.count(("operator operator",)) == 1 and len(rows) == 7


@pytest.mark.parametrize("order,why", [
    (_fo("sa-r", buy=False), "opening longs only"),
    (_fo("sa-r", sec="OPT"), "US stock entries only"),
    (_fo("sa-r", ccy="SGD"), "US stock entries only"),
    (_fo("sa-r", cost=None), "bounded all-in cost"),
    (_fo("sa-r", day=None), "trading day is unknown"),
    (_fo("sa-r", cost=1501), "per-order cap"),
])
def test_f6_stage_2_refusals_leave_the_counters_untouched(tmp_path, order, why):
    s = _store(tmp_path, stage=2)
    before = s.fence_state()
    with pytest.raises(FenceRefused, match=why):
        s.fence_debit(order, at=AT)
    assert s.fence_state() == before


def test_f6_parallel_debits_from_two_processes_never_exceed_the_day_cap(tmp_path):
    path = tmp_path / "f.sqlite3"
    _store(tmp_path, stage=2)
    stores = [SqliteOrderStore(path), SqliteOrderStore(path)]
    ok: list[str] = []

    def worker(k):
        for i in range(10):
            try:
                stores[k].fence_debit(_fo(f"sa-p{k}-{i}", cost=1000, day=DAY1), at=AT)
                ok.append(f"{k}-{i}")
            except FenceRefused:
                pass
    ts = [threading.Thread(target=worker, args=(k,)) for k in (0, 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(ok) == 3 and SqliteOrderStore(path).fence_state()["day_usd"] == D(3000)


# ================================================================== S1-S3: runtime review

async def _loop_stall(coro):
    """Run `coro` beside a 50 ms ticker; return (result or exception, longest gap)."""
    ticks = []

    async def ticker():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)
    t = asyncio.create_task(ticker())
    await asyncio.sleep(0.1)
    try:
        out = await coro
    except Exception as e:  # noqa: BLE001
        out = e
    ticks.append(time.monotonic())
    t.cancel()
    return out, max(b - a for a, b in zip(ticks, ticks[1:]))


def test_s1_a_locked_db_refuses_without_stalling_the_event_loop(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2)
        other = sqlite3.connect(str(tmp_path / "orders.sqlite3"), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")                  # another process holds the write lock
        out, gap = await _loop_stall(c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-locked")))
        other.execute("ROLLBACK")
        await c.aclose()
        return ib, out, gap
    ib, out, gap = run(go())
    assert isinstance(out, BrokerError) and "not sent" in out.message
    assert ib.placed == [] and gap < 1.0, gap


def test_s2_a_locked_id_map_write_is_a_broker_refusal_not_a_raw_sqlite_error(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2)

        def locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")
        c.orders.record_send = locked
        with pytest.raises(BrokerError, match="id map / sell reservation not saved .*not sent"):
            await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-locked2"))
        await c.aclose()
        return ib
    assert run(go()).placed == []


def test_s2_a_locked_id_write_after_the_send_reports_the_order_not_an_error(tmp_path, admitted_test_entry):
    async def go():
        ib, c = await _client(tmp_path, stage=2)

        def locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")
        c.orders.record_ids = locked
        o = await c.submit_order(req(qty=1, limit_price=50.0, client_order_id="sa-sent"))
        await c.aclose()
        return ib, o
    ib, o = run(go())
    assert len(ib.placed) == 1 and o is not None


def test_s3_a_fence_refused_order_is_not_left_looking_uncertain(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2)
        with pytest.raises(BrokerError, match="per-order cap"):
            await c.submit_order(req(qty=40, limit_price=50.0, client_order_id="sa-over"))
        found = await c.get_order_by_client_id("sa-over")
        await c.aclose()
        return ib, found
    ib, found = run(go())
    assert ib.placed == [] and found is None


# ============================================ T1-T4 (lead rulings on the e229104 review)

def _alerts(c):
    out = []
    c.session.alert = lambda level, title, body, key: out.append((level, title, body))
    return out


def _flaky(store, fails):
    """record_send raises `fails` times (a locked orders DB), then writes for real."""
    real, calls = store.record_send, []

    def send(*a, **k):
        calls.append(1)
        if len(calls) <= fails:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    store.record_send = send
    return calls


def test_t1_an_exit_refused_by_a_locked_orders_db_is_retried_and_sent(tmp_path, monkeypatch):
    from stock_agent.ibkr import client as client_mod
    monkeypatch.setattr(client_mod, "SELL_SAVE_PAUSE_S", 0)

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=2)
        calls = _flaky(c.orders, 2)
        await c.submit_order(_exit(qty=2, cid="sa-exit-t1"))
        assert len(calls) == 3 and len(ib.placed) == 1
        assert set(c.orders.open_sell_intents()) == {"sa-exit-t1"}
        await c.aclose()
    run(go())


def test_t1_the_exit_retry_is_bounded_alerts_and_never_sends_without_the_intent(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=2)
        alerts = _alerts(c)
        other = sqlite3.connect(str(tmp_path / "orders.sqlite3"), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")                  # held for the whole exit
        t0 = time.monotonic()
        out, gap = await _loop_stall(c.submit_order(_exit(qty=2, cid="sa-exit-t1b")))
        took = time.monotonic() - t0
        other.execute("ROLLBACK")
        assert isinstance(out, BrokerError) and "not sent" in out.message
        assert ib.placed == [] and c.orders.open_sell_intents() == {}
        assert 1.4 <= took < 3.5 and gap < 1.0, (took, gap)          # about 2 s, loop never stalled
        assert [a[0] for a in alerts if "exit not sent" in a[1]] == ["critical"]
        await c.submit_order(_exit(qty=2, cid="sa-exit-t1c"))         # unlocked: the exit goes
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_t1_a_resting_stop_is_not_cancelled_while_the_orders_db_is_locked(tmp_path, monkeypatch):
    from stock_agent.ibkr import client as client_mod
    monkeypatch.setattr(client_mod, "SELL_SAVE_PAUSE_S", 0)

    async def go():
        ib, c = await _client(tmp_path, stage=2, lot=2)
        alerts = _alerts(c)
        stop = await c.submit_order(req(side="sell", qty=2, position_intent="sell_to_close", type="stop",
                                        stop_price=40.0, limit_price=None, time_in_force="gtc",
                                        client_order_id="sa-stop-t1"))
        other = sqlite3.connect(str(tmp_path / "orders.sqlite3"), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(BrokerError, match="stays resting"):
            await c.cancel_order(stop.id)
        other.execute("ROLLBACK")
        assert ib.cancelled == [] and ib._trades[-1].orderStatus.status != "Cancelled"
        assert [a[0] for a in alerts if "not cancelled" in a[1]] == ["critical"]
        await c.cancel_order(stop.id)                                 # writable again: cancels
        assert len(ib.cancelled) == 1
        await c.aclose()
    run(go())


def _restorable(tmp_path):
    """A stage 1 client on a file DB, its ticket armed, and an operator backup of that DB."""
    async def go():
        ib, c = await _client(tmp_path, stage=1)
        await c.entry_stage_action(by="operator", approve_probe=_ticket(ib))
        await c.entry_stage_action(by="operator", resubmit_off=True)
        src, dst = sqlite3.connect(str(tmp_path / "orders.sqlite3")), sqlite3.connect(str(tmp_path / "backup"))
        src.backup(dst)
        src.close()
        dst.close()
        got = await _send(c, _pq(ib))
        assert got["sent"] and len(ib.placed) == 1
        c.probe_ref = got["ref"]
        return ib, c
    return go()


async def _restore_and_restart(tmp_path, c):
    """Close, put the older orders file back (the high-water sidecar is outside it), and
    start a new process on a gateway that no longer lists the probe (filled and gone)."""
    import os
    import shutil
    await c.aclose()
    c.orders.close()
    for side in ("", "-wal", "-shm"):
        p = tmp_path / f"orders.sqlite3{side}"
        if p.exists():
            os.remove(p)
    shutil.copy(tmp_path / "backup", tmp_path / "orders.sqlite3")
    ib2, c2 = make()
    c2.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    c2.settings = c2.session.settings = dataclasses.replace(c2.settings, expected_regime="margin_no_borrow", entry_stage=1)
    alerts = _alerts(c2)
    own_lot(c2, ib2, 2)
    assert await c2.connect()
    await c2.get_account()
    return ib2, c2, alerts


def test_t2_restoring_an_older_orders_db_forces_stage_1_and_never_rearms_the_probe(tmp_path, monkeypatch):
    """test_harness test_m2_restoring[filled_and_gone]: the restored file had the ticket
    armed and no debit, so the same one-share probe was sent again (undetected)."""
    async def go():
        ib, c = await _restorable(tmp_path)
        ib2, c2, alerts = await _restore_and_restart(tmp_path, c)
        st = c2.orders.fence_state()
        assert st["stage"] == 1 and st["ticket"] is None
        ref = c.probe_ref
        assert not (await _send(c2, _pq(ib2)))["sent"]         # no ticket, rolled back
        with pytest.raises(BrokerError, match="does not match its high-water"):
            await c2.submit_order(req(qty=1, limit_price=30.0, client_order_id=ref))
        assert ib2.placed == [] and c2.orders.probe_record() is None   # rolled back: no probe proof
        with pytest.raises((BrokerError, ValueError)):                # never stage 2 from a rollback
            await c2.entry_stage_action(by="operator", set_stage=2)
        assert [a[0] for a in alerts if "rolled back" in a[1]] == ["critical"]
        with pytest.raises(ValueError, match="clear_rollback"):       # no re-arm while behind
            await c2.entry_stage_action(by="operator", approve_probe=_ticket(ib2))
            await c2.entry_stage_action(by="operator", resubmit_off=True)
        with pytest.raises(BrokerError, match="ambiguous.*own cancels too"):   # N4 + risk 335cbf1 (1)
            await c2.submit_order(_exit(cid="sa-exit-r"))
        assert ib2.placed == []
        st = await c2.entry_stage_action(by="operator", clear_rollback=True)
        assert st["stage"] == 1 and st["ticket"] is None and c2.orders.fence_rollback() is None
        # N4a: the lost probe identity stays quarantined (outcome unknown), never resent
        assert ref in {q["client_order_id"] for q in c2.orders.quarantined()}
        with pytest.raises(BrokerError):
            await c2.submit_order(req(qty=1, limit_price=30.0, client_order_id=ref))
        assert not (await _send(c2, _pq(ib2)))["sent"]          # N4b: the used probe is kept
        monkeypatch.setattr(entry_fence, "STAGE_CAP", entry_fence.fresh_state.production_cap)
        # Stage 2 fast path (STAGE_CAP 2): still never stage 2 from here, the lost probe
        # identity stays an unresolved intent
        with pytest.raises(BrokerError, match="unresolved entry intents"):
            await c2.entry_stage_action(by="operator", set_stage=2)
        # risk on 335cbf1 (1): the probe was consumed (no refund): every write stays held after
        # the clear, exits and own cancels too, for the staffed broker route
        with pytest.raises(BrokerError, match="own cancels too"):
            await c2.submit_order(_exit(cid="sa-exit-r"))
        assert ib2.placed == []
        await c2.aclose()
    run(go())


def test_t2_a_missing_high_water_with_fence_history_counts_as_rolled_back(tmp_path):
    s = _store(tmp_path, stage=2)
    s.fence_debit(_fo("sa-a", cost=100), at=AT)
    assert s.fence_rollback() is None
    (tmp_path / "f.sqlite3.hw").unlink()
    assert "missing" in s.fence_rollback() and s.fence_state()["stage"] == 1
    with pytest.raises(FenceRefused, match="missing"):
        s.fence_debit(_fo("sa-b", cost=100), at=AT)
    fresh = SqliteOrderStore(tmp_path / "g.sqlite3")                   # a new DB: nothing to compare
    assert fresh.fence_rollback() is None


def test_t3_a_cancel_with_a_late_partial_fill_is_not_terminal_until_proven():
    """Exit sequence: cancel -> proof -> next SELL. The cancel is broker-confirmed but the
    10 shares it filled first have not been delivered as executions yet."""
    async def go():
        ib, c, t = await _sell_29()
        oid = str(t.order.permId)
        t.orderStatus.filled, t.orderStatus.remaining = 10, 19         # status only, executions late
        await c.cancel_order(oid)
        o = await c.wait_terminal(oid, timeout_s=0.05, poll_s=0.01)
        assert not o.is_terminal and o.status == "pending_proof"
        with pytest.raises(BrokerError, match="one live SELL per contract"):
            await c.submit_order(_exit(qty=19, cid="sa-exit-m"))
        t.orderStatus.filled, t.orderStatus.remaining = 0, 29
        ib.fill(t, 10, 50.0, "0000ex.10")                              # the executions arrive
        ib.positions = [Position(LIVE, stock(), 19, 40.0)]
        o = await c.wait_terminal(oid, timeout_s=0.05, poll_s=0.01)
        assert o.is_terminal and o.filled_qty == 10
        with pytest.raises(BrokerError, match="opening short"):        # sized by the fresh 19
            await c.submit_order(_exit(qty=20, cid="sa-exit-m20"))
        await c.submit_order(_exit(qty=19, cid="sa-exit-m19"))
        assert len(ib.placed) == 2
        await c.aclose()
    run(go())


def test_t4_an_unopenable_orders_db_means_no_start_and_an_alert(tmp_path):
    from stock_agent.ibkr.client import _default_order_store
    (tmp_path / "ibkr_orders.sqlite3").mkdir()                        # not a DB file: cannot open
    store = _default_order_store(SimpleNamespace(DATA_DIR=tmp_path))
    assert getattr(store, "unavailable", None)

    async def go():
        ib, c = make()
        c.orders = store
        alerts = _alerts(c)
        assert await c.connect() is False
        with pytest.raises(BrokerError):
            await c.submit_order(_exit())
        assert ib.placed == [] and [a[0] for a in alerts] == ["critical"]
    run(go())


def test_t4_the_scheduler_routes_ibkr_session_alerts_to_the_alert_service():
    """Before: IbkrSession.alert was never set in production, so its critical alerts
    (orders DB, rollback, markers) reached the log only."""
    from stock_agent.scheduler import StockAgentScheduler
    got = []
    fake = SimpleNamespace(broker=SimpleNamespace(session=SimpleNamespace(alert=None)),
                           _queue_ledger_alert=lambda sev, title, body, key=None: got.append((sev, title, key)))
    StockAgentScheduler._wire_broker_alerts(fake)
    fake.broker.session.alert("critical", "IBKR orders DB unavailable", "x", "ibkr:orders-db")
    assert got == [("critical", "IBKR orders DB unavailable", "ibkr:orders-db")]
