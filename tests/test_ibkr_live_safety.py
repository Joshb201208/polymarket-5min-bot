"""IBKR-only live-money cases over FakeIbkr (brief I9, I17, I19, I22, I23; INTERFACES §10).
They skip until IbkrClient is on the branch. Synthetic account ids, round prices."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime

import pytest

from stock_agent.broker import BrokerError, OrderRequest
from tests.fakes import ET
from tests.ibkr_fee_cert import ready_for_opens_async
from tests.fakes.ibkr import FakeGateway, FakeIbkr, client_kwargs, write_gateway_marker

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))

ACCOUNT = "U0000001"
PAPER = "DU0000001"


def run(coro):
    return asyncio.run(coro)


def _client_cls():
    try:
        from stock_agent.ibkr.client import IbkrClient
    except ImportError:
        pytest.skip("IbkrClient is not on this branch yet (ibkr_equity_broker_engineer)")
    return IbkrClient


@pytest.fixture
def gw(world):
    g = FakeGateway(world.clock, account=ACCOUNT, cash=10_000.0)
    g.behaviour.settled_cash_reported = True   # these tests buy before checking exits
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    return g


@pytest.fixture
def paper_gw(world, monkeypatch, marker_dir):
    """Lead 29 Dec 2026 (A): live runs no options, so the option cases run on the paper
    tuple (DU, 127.0.0.1:4002, the strict paper marker path, regime cash)."""
    import os
    from pathlib import Path

    from stock_agent.ibkr import gateway_marker

    monkeypatch.setattr(gateway_marker, "PAPER_MODE_FILE", Path(marker_dir) / "mode")
    monkeypatch.setattr(gateway_marker, "_paper_health_uid", os.geteuid)
    g = FakeGateway(world.clock, account=PAPER, cash=10_000.0)
    g.behaviour.settled_cash_reported = True
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    return g


PAPER_ENV = {"IBKR_ACCOUNT": "DU0000001", "IBKR_ALLOW_LIVE": "false", "IBKR_PORT": "4002"}


@pytest.fixture
def marker_dir(tmp_path):
    return tmp_path / "ibkr-health"


@pytest.fixture(autouse=True)
def _healthy_marker(marker_dir, monkeypatch):
    """A fresh write_enabled/verified gateway health marker unless a test overrides it."""
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", write_gateway_marker(marker_dir))


def make(world, gw, monkeypatch, **env):
    cls = _client_cls()
    base = {"BROKER": "ibkr", "IBKR_ACCOUNT": ACCOUNT, "IBKR_ALLOW_LIVE": "true", "IBKR_CLIENT_ID": "17"}
    base.update(env)
    for k, v in base.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    from stock_agent.config import Config  # the class; the world fixture patches it
    from tests.fakes.ibkr import sync_ibkr_config

    sync_ibkr_config(monkeypatch, Config)
    client = cls(config=Config, ib=FakeIbkr(gw), **client_kwargs(gw, Config))
    from tests.fakes.ibkr import reads_account_before_writes

    reads_account_before_writes(client)   # the bot's pre-trade account refresh
    try:  # broker_execution's options desk, as the factory attaches it
        from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options
    except ImportError:
        pass
    else:
        attach_ibkr_options(client)
    return client


def buy(cid, qty=1, limit=50.05):
    return OrderRequest(symbol="AAA", side="buy", qty=qty, type="limit", time_in_force="day",
                        client_order_id=cid, position_intent="buy_to_open", limit_price=limit)


# ---------------------------------------------------------------- IbApi shape
def test_fake_ibkr_implements_every_ibapi_member():
    try:
        from stock_agent.ibkr.ib_api import IbApi
    except ImportError:
        pytest.skip("stock_agent/ibkr/ib_api.py is not on this branch yet")
    names = [n for n in dir(IbApi) if not n.startswith("_")]
    fake = FakeIbkr(FakeGateway.__new__(FakeGateway))
    missing = [n for n in names if not hasattr(fake, n)]
    assert missing == []
    for n in names:
        proto = getattr(IbApi, n)
        if not callable(proto) or n.endswith("Event"):
            continue
        want = [p for p in inspect.signature(proto).parameters if p != "self"]
        have = inspect.signature(getattr(fake, n)).parameters
        assert all(p in have or any(h.kind in (h.VAR_POSITIONAL, h.VAR_KEYWORD) for h in have.values())
                   for p in want), n


# ------------------------------------------------------- live gate (I9, I19)
@pytest.mark.parametrize("env", [{"IBKR_ALLOW_LIVE": None}, {"IBKR_ALLOW_LIVE": "false"},
                                 {"IBKR_ACCOUNT": None}, {"IBKR_ACCOUNT": "U0000002"}])
def test_live_without_allow_or_matching_pin_is_read_only(world, gw, monkeypatch, env):
    async def go():
        b = make(world, gw, monkeypatch, **env)
        acct = await b.get_account()  # reads work
        assert acct.equity > 0
        with pytest.raises(BrokerError):
            await b.submit_order(buy("ls-ro-1"))
        assert gw.orders == {}  # nothing of any kind reached the gateway
        with pytest.raises(BrokerError):
            await b.exercise("AAA261218C00050000")
        assert gw.exercise_requests == []
    run(go())


# ------------------------------------------- gateway health marker (lead ruling)
@pytest.mark.parametrize("marker", [
    {"mode": "read_only\n"},
    {"settings": "unverified\n"},
    {"status": "starting\n"},
    {"age_s": 400.0},              # stale: older than the 180 s freshness window
    {"mode": None},                # missing files
    {"status": None, "mode": None, "settings": None},
], ids=["mode-read-only", "settings-unverified", "status-not-ready", "stale", "mode-missing", "all-missing"])
def test_unhealthy_gateway_marker_is_read_only(world, gw, monkeypatch, marker_dir, marker):
    write_gateway_marker(marker_dir, **marker)

    async def go():
        b = make(world, gw, monkeypatch)
        assert (await b.get_account()).equity > 0      # reads still work
        with pytest.raises(BrokerError):
            await b.submit_order(buy("ls-mk-1"))
        with pytest.raises(BrokerError):
            await b.exercise("AAA261218C00050000")
        assert gw.orders == {} and gw.exercise_requests == []
    run(go())


def test_marker_going_stale_mid_session_stops_writes(world, gw, monkeypatch, marker_dir):
    async def go():
        b = make(world, gw, monkeypatch)
        await b.submit_order(buy("ls-mk-ok"))
        n = len(gw.orders)
        write_gateway_marker(marker_dir, age_s=400.0)  # the health writer stopped refreshing
        with pytest.raises(BrokerError):
            await b.submit_order(buy("ls-mk-stale"))
        assert len(gw.orders) == n
    run(go())


# Lead ruling (split gate): markers seen valid on THIS gateway generation and then stale or
# missing block opening writes only; risk-reducing writes on bot-owned quantity (close or
# reduce, protective stop no larger than held, non-growing modify, cancel own) still go,
# with ONE critical alert. A fresh explicit read_only/unverified marker, an invalid marker,
# or markers never seen valid on this generation block everything.

def sell(cid, qty, *, typ="limit", limit=49.95, stop=None, tif="day"):
    return OrderRequest(symbol="AAA", side="sell", qty=qty, type=typ, time_in_force=tif, client_order_id=cid,
                        position_intent="sell_to_close", limit_price=limit if typ == "limit" else None,
                        stop_price=stop)


def _alerts(b):
    out: list = []
    b.session.alert = lambda *a: out.append(a)
    return out


async def _own_aaa(b, world, gw, qty, n):
    o = await b.submit_order(buy(f"sa-own-{n}", qty=qty))
    world.clock.advance(61)
    await asyncio.sleep(0)
    gw.pump()
    done = await b.wait_terminal(o.id, timeout_s=60)
    assert done.status == "filled" and done.filled_qty == qty
    await b._settle_sleep(5.1)  # F3: a permit summary goes out >= 5 s after the last fill callback


def test_stale_after_latch_allows_only_risk_reducing_stock_writes(world, gw, monkeypatch, marker_dir):
    async def go():
        b = make(world, gw, monkeypatch)
        alerts = _alerts(b)
        await _own_aaa(b, world, gw, 3, 1)
        gw.manual_trade(gw.stock("AAA"), "BUY", 5, 50.0)              # 5 foreign shares on the symbol
        write_gateway_marker(marker_dir, age_s=400.0)                  # health writer stopped
        n = len(gw.orders)
        with pytest.raises(BrokerError):
            await b.submit_order(buy("sa-open-2"))                     # opening: refused
        with pytest.raises(BrokerError):
            await b.submit_order(sell("sa-too-big", 4))                # > own 3 (5 are foreign)
        assert len(gw.orders) == n
        stop = await b.submit_order(sell("sa-stop-1", 3, typ="stop", stop=45.0, tif="gtc"))
        assert len(gw.orders) == n + 1 and stop.client_order_id == "sa-stop-1"
        with pytest.raises(BrokerError):
            await b.submit_order(sell("sa-exit-extra", 1))             # own 3 are already under the stop
        await b.cancel_order(stop.id)                                  # cancel own: allowed
        world.clock.advance(5)
        gw.pump()
        assert (await b.wait_terminal(stop.id, timeout_s=30)).status == "canceled"
        assert [a[1] for a in alerts if "foreign" not in a[2]] == [alerts[-1][1]]   # one marker alert
        assert [a[0] for a in alerts if "foreign" in a[2]] == ["critical"]         # R3: one latch alert
    run(go())


def test_missing_marker_after_latch_still_lets_the_bot_exit(world, gw, monkeypatch, marker_dir):
    async def go():
        b = make(world, gw, monkeypatch)
        alerts = _alerts(b)
        await _own_aaa(b, world, gw, 2, 2)
        write_gateway_marker(marker_dir, status=None, mode=None, settings=None)
        ex = await b.submit_order(sell("sa-exit-2", 2))
        assert ex.client_order_id == "sa-exit-2"
        with pytest.raises(BrokerError):
            await b.submit_order(buy("sa-open-3"))
        assert [a[0] for a in alerts] == ["critical"]
    run(go())


def test_stale_on_a_new_generation_without_latch_blocks_exits(world, gw, monkeypatch, marker_dir):
    async def go():
        b = make(world, gw, monkeypatch)
        await _own_aaa(b, world, gw, 2, 3)
        b.ib.disconnect()                                              # reconnect = new generation
        write_gateway_marker(marker_dir, age_s=400.0)
        await b.connect()
        n = len(gw.orders)
        with pytest.raises(BrokerError):
            await b.submit_order(sell("sa-exit-nolatch", 2))
        assert len(gw.orders) == n
    run(go())


def test_fresh_read_only_marker_blocks_exits_too(world, gw, monkeypatch, marker_dir):
    async def go():
        b = make(world, gw, monkeypatch)
        alerts = _alerts(b)
        await _own_aaa(b, world, gw, 2, 4)
        write_gateway_marker(marker_dir, mode="read_only\n")
        n = len(gw.orders)
        with pytest.raises(BrokerError):
            await b.submit_order(sell("sa-exit-ro", 2))
        assert len(gw.orders) == n
        assert alerts and "exits cannot submit" in alerts[0][1]
    run(go())


def test_fresh_unverified_after_latch_blocks_opens_but_allows_exits(world, gw, monkeypatch, marker_dir):
    """Lead ruling (38913aa): settings=unverified after a valid latch is degraded, not a stop;
    only a fresh mode=read_only stops everything."""
    async def go():
        b = make(world, gw, monkeypatch)
        await _own_aaa(b, world, gw, 2, 6)
        write_gateway_marker(marker_dir, settings="unverified\n")
        n = len(gw.orders)
        with pytest.raises(BrokerError):
            await b.submit_order(buy("sa-open-unv"))
        assert len(gw.orders) == n
        ex = await b.submit_order(sell("sa-exit-unv", 2))
        assert ex.client_order_id == "sa-exit-unv" and len(gw.orders) == n + 1
    run(go())


def test_invalid_marker_blocks_exits(world, gw, monkeypatch, marker_dir):
    async def go():
        b = make(world, gw, monkeypatch)
        await _own_aaa(b, world, gw, 2, 5)
        (marker_dir / "mode").chmod(0o666)                             # group/world writable
        n = len(gw.orders)
        with pytest.raises(BrokerError):
            await b.submit_order(sell("sa-exit-inv", 2))
        assert len(gw.orders) == n
    run(go())


def test_stale_after_latch_allows_closing_a_bot_option_spread_not_opening(world, paper_gw, monkeypatch, marker_dir):
    gw = paper_gw                                   # paper scope (lead 29 Dec 2026, A)
    from datetime import date

    from stock_agent.options_exec import close_legs, open_legs, order_body

    exp = date(2026, 12, 18)
    short, long_ = gw.add_option("AAA", exp, 50, "P"), gw.add_option("AAA", exp, 45, "P")
    gw.price(short, 2.00, 2.10)
    gw.price(long_, 0.80, 0.90)
    s_sym, l_sym = "AAA261218P00050000", "AAA261218P00045000"

    async def go():
        b = make(world, gw, monkeypatch, **PAPER_ENV)
        if getattr(b, "options", None) is None:
            pytest.skip("IbkrOptions is not attachable on this branch (broker_execution_engineer)")
        await b.get_account()  # connect first: the underlying proof reads contract details
        await ready_for_opens_async(monkeypatch, b.options, gw)  # the desk's scan-time fee certification
        alerts = _alerts(b)
        legs = open_legs([(s_sym, "sell", 1), (l_sym, "buy", 1)])
        o = await b.submit_raw_order(order_body(legs, 1, -1.05, "sa-cs-open", expect="credit"))
        world.clock.advance(61)
        await asyncio.sleep(0)
        gw.pump()
        assert (await b.wait_terminal(o.id, timeout_s=60)).status == "filled"
        write_gateway_marker(marker_dir, age_s=400.0)
        n = len(gw.orders)
        with pytest.raises(BrokerError):                               # a second opening: refused
            await b.submit_raw_order(order_body(legs, 1, -1.05, "sa-cs-open-2", expect="credit"))
        assert len(gw.orders) == n
        c = await b.submit_raw_order(order_body(close_legs(legs), 1, 0.90, "sa-cs-close", expect="debit"))
        assert c.client_order_id == "sa-cs-close" and len(gw.orders) == n + 1
        assert [a[0] for a in alerts] == ["critical"]
    run(go())


def test_stale_after_latch_allows_cancelling_a_resting_bot_option_order(world, paper_gw, monkeypatch, marker_dir):
    gw = paper_gw                                   # paper scope (lead 29 Dec 2026, A)
    from datetime import date

    from stock_agent.options_exec import open_legs, order_body

    exp = date(2026, 12, 18)
    for k, bid, ask in ((50, 2.00, 2.10), (45, 0.80, 0.90)):
        gw.price(gw.add_option("AAA", exp, k, "P"), bid, ask)

    async def go():
        b = make(world, gw, monkeypatch, **PAPER_ENV)
        if getattr(b, "options", None) is None:
            pytest.skip("IbkrOptions is not attachable on this branch (broker_execution_engineer)")
        await b.get_account()  # connect first: the underlying proof reads contract details
        await ready_for_opens_async(monkeypatch, b.options, gw)  # the desk's scan-time fee certification
        alerts = _alerts(b)
        legs = open_legs([("AAA261218P00050000", "sell", 1), ("AAA261218P00045000", "buy", 1)])
        o = await b.submit_raw_order(order_body(legs, 1, -1.60, "sa-cs-rest", expect="credit"))  # rests
        world.clock.advance(5)
        gw.pump()
        o = await b.get_order_by_client_id("sa-cs-rest")              # permId has arrived by now
        assert o is not None and not o.id.startswith("pending:")
        write_gateway_marker(marker_dir, age_s=400.0)
        await b.cancel_order(o.id)                                     # cancel own: allowed
        world.clock.advance(5)
        gw.pump()
        assert (await b.wait_terminal(o.id, timeout_s=30)).status == "canceled"
        assert [a[0] for a in alerts] == ["critical"]
    run(go())


def test_pending_combo_id_still_cancels_after_the_perm_id_arrives(world, paper_gw, monkeypatch):
    gw = paper_gw                                   # paper scope (lead 29 Dec 2026, A)
    from datetime import date

    from stock_agent.options_exec import open_legs, order_body

    exp = date(2026, 12, 18)
    for k, bid, ask in ((50, 2.00, 2.10), (45, 0.80, 0.90)):
        gw.price(gw.add_option("AAA", exp, k, "P"), bid, ask)

    async def go():
        b = make(world, gw, monkeypatch, **PAPER_ENV)
        if getattr(b, "options", None) is None:
            pytest.skip("IbkrOptions is not attachable on this branch (broker_execution_engineer)")
        await b.get_account()  # connect first: the underlying proof reads contract details
        await ready_for_opens_async(monkeypatch, b.options, gw)  # the desk's scan-time fee certification
        legs = open_legs([("AAA261218P00050000", "sell", 1), ("AAA261218P00045000", "buy", 1)])
        o = await b.submit_raw_order(order_body(legs, 1, -1.60, "sa-cs-pend", expect="credit"))  # rests
        world.clock.advance(5)
        gw.pump()
        await b.cancel_order(o.id)                                     # the id the caller was given
        world.clock.advance(5)
        gw.pump()
        assert (await b.wait_terminal(o.id, timeout_s=30)).status == "canceled"
    run(go())


def test_every_order_carries_the_pinned_account(world, gw, monkeypatch):
    gw.managed = [ACCOUNT, "U0000009"]  # other managed accounts are allowed (§10 b)

    async def go():
        b = make(world, gw, monkeypatch)
        await b.submit_order(buy("ls-acct-1"))
        assert [r.order.account for r in gw.orders.values()] == [ACCOUNT]
    run(go())


# ------------------------------------------------------------ connectivity
def test_no_submit_while_upstream_is_lost_or_before_resync(world, gw, monkeypatch):
    async def go():
        b = make(world, gw, monkeypatch)
        await b.get_account()
        gw.competing_session()
        with pytest.raises(BrokerError):
            await b.submit_order(buy("ls-lost-1"))
        assert gw.orders == {}
        gw.restore_upstream(data_lost=True)
        world.clock.advance(60)                     # R13: the reconnect's beat is a newer minute
        await asyncio.sleep(0)
        with pytest.raises(BrokerError):            # R5: restore closes the socket
            await b.submit_order(buy("ls-lost-2"))
        assert gw.orders == {}
        assert await b.connect()                    # a new connection's batch proves it
        await b.get_account()
        o = await b.submit_order(buy("ls-lost-2"))  # after a fresh sync it trades again
        assert o.client_order_id == "ls-lost-2"
    run(go())


# ------------------------------------------- id map durability across midnight
def test_order_sent_before_a_crash_is_never_reported_unknown(world, gw, monkeypatch):
    """Write-ahead id map (§8): the bot sends, crashes, the order fills while the bot is
    down, midnight passes, and IB Gateway no longer re-serves the execution. The adapter
    must not answer None ("never sent"), or the caller would send a duplicate."""
    async def go():
        b = make(world, gw, monkeypatch)
        await b.submit_order(buy("ls-wal-1", limit=45.00))
        await b.close()
        gw.restart()
        gw.price(gw.stock("AAA"), 44.90, 44.95)  # fills while the bot is down
        world.clock.set_et(2026, 11, 24, 9, 0)
        b2 = make(world, gw, monkeypatch)
        try:
            o = await b2.get_order_by_client_id("ls-wal-1")
        except BrokerError as e:
            assert e.uncertain
        else:
            assert o is not None
        assert gw.position(gw.stock("AAA")) == 1
    run(go())


# ------------------------------------------------------ foreign items (I22)
def test_manual_option_trade_in_a_held_contract_is_marked_foreign(world, gw, monkeypatch):
    from datetime import date

    put = gw.add_option("AAA", date(2026, 12, 18), 45, "P")
    gw.price(put, 0.80, 0.90)

    async def go():
        b = make(world, gw, monkeypatch)
        gw.seed_position(put, 1, 0.85)
        gw.manual_trade(put, "BUY", 1, 0.90)
        acts = await b.get_activities(("FILL",))
        assert [a.get("foreign") for a in acts] == [True]
        pos = {p.symbol: p.qty for p in await b.get_positions()}
        assert pos["AAA261218P00045000"] == 2  # netted at the broker; the journal keeps 1
    run(go())


def test_commission_currency_and_gst_come_from_the_report(world, gw, monkeypatch):
    async def go():
        b = make(world, gw, monkeypatch)
        o = await b.submit_order(buy("ls-fee-1"))
        world.clock.advance(5)
        await asyncio.sleep(0)
        done = await b.wait_terminal(o.id, timeout_s=30)
        acts = await b.get_activities(("FILL",), order_id=done.id)
        assert [round(float(a["commission"]), 2) for a in acts] == [1.09]  # 1.00 minimum + 9% GST
        assert [a["commission_currency"] for a in acts] == ["USD"]
    run(go())


# ------------------------------------------------ starter close proof over IBKR fills
def test_starter_close_proof_links_ibkr_perm_id_and_bot_sld_sides(world, gw, monkeypatch, tmp_path):
    """Replaces "verified by reading the code": the IBKR FILL rows the ledger replays carry
    order_id == the submitted order's id (str(permId)) and side BOT->buy / SLD->sell, so
    Ledger._starter_close_proven links a starter's entry and proves its close."""
    from decimal import Decimal

    from stock_agent.reconcile import _ingest_activities
    from tests.ledger_helpers import make_ledger

    async def go():
        b = make(world, gw, monkeypatch)
        led = make_ledger(tmp_path / "ledger", broker=b, alerts=[], clock=world.clock.now)
        o = await b.submit_order(buy("sa-starter-1", qty=2))
        assert o.id.isdigit() and int(o.id) > 0                       # permId, known at submit
        world.clock.advance(61)
        await asyncio.sleep(0)
        gw.pump()
        entry = await b.wait_terminal(o.id, timeout_s=60)
        assert entry.status == "filled" and entry.id == o.id
        _ingest_activities(led, await b.get_activities(("FILL",)))
        rows = led.store.query("SELECT order_id, side, qty FROM broker_activities WHERE symbol='AAA'")
        assert [(r["order_id"], r["side"], r["qty"]) for r in rows] == [(o.id, "buy", 2.0)]
        assert not led._starter_close_proven("AAA", o.id, Decimal(2))   # still held at the broker

        s = await b.submit_order(sell("sa-starter-exit-1", 2))
        world.clock.advance(61)
        await asyncio.sleep(0)
        gw.pump()
        assert (await b.wait_terminal(s.id, timeout_s=60)).status == "filled"
        _ingest_activities(led, await b.get_activities(("FILL",)))
        sides = led.store.query("SELECT side FROM broker_activities WHERE symbol='AAA' AND order_id=?", (s.id,))
        assert [r["side"] for r in sides] == ["sell"]
        assert led._starter_close_proven("AAA", o.id, Decimal(2))
        assert not led._starter_close_proven("AAA", s.id, Decimal(2))   # a sell id never anchors an entry
        assert not led._starter_close_proven("AAA", o.id, Decimal(3))   # entry fills must cover filled_qty
    run(go())


# ---------------------------------------------------------------- Phase B gateway knobs (FakeGateway)


def _quick(b):
    """Bound unanswered requests at 0.5 s so a knob test does not wait 15 s."""
    import dataclasses

    b.settings = b.session.settings = dataclasses.replace(b.settings, request_timeout=0.5)
    return b


def test_knob_account_resubscribe_unanswered_connect_and_account_need_no_resubscribe(world, gw, monkeypatch):
    async def go():
        assert gw.behaviour.account_resubscribe_unanswered        # the real Gateway's behaviour
        b = make(world, gw, monkeypatch)
        assert await asyncio.wait_for(b.connect(), 10)
        assert (await asyncio.wait_for(b.get_account(), 10)).equity == 10_000
        assert b.session.account_proof_reason() is None
    run(go())


def test_knob_account_summary_unanswered_latches_entries_but_exits_pass(world, gw, monkeypatch):
    async def go():
        b = _quick(make(world, gw, monkeypatch))
        await _own_aaa(b, world, gw, 2, 31)
        gw.behaviour.account_summary_unanswered = True
        with pytest.raises(BrokerError, match="timed out"):
            await b.get_account()
        n = len(gw.orders)
        with pytest.raises(BrokerError, match="paused"):
            await b.submit_order(buy("sa-open-31"))
        ex = await b.submit_order(sell("sa-exit-31", 2))             # the bot's own exit still goes
        assert ex.client_order_id == "sa-exit-31" and len(gw.orders) == n + 1
        gw.behaviour.account_summary_unanswered = False
        await b._settle_sleep(5.1)                                   # after the exit's fill (F3)
        await b.get_account()                                        # verified refresh clears it
        assert "account_proof" not in b.session.entry_blocks
    run(go())


def test_knob_completed_orders_unanswered_keeps_a_miss_uncertain(world, gw, monkeypatch):
    async def go():
        gw.behaviour.completed_orders_unanswered = True
        b = _quick(make(world, gw, monkeypatch))
        assert await b.connect()
        with pytest.raises(BrokerError) as e:
            await b.get_order("123456")
        assert e.value.uncertain and e.value.kind != "not_found"
    run(go())


def test_knob_account_stream_frozen_does_not_feed_entries_and_silence_fails_closed(world, gw, monkeypatch):
    async def go():
        gw.behaviour.account_stream_frozen = True
        b = make(world, gw, monkeypatch)
        alerts = _alerts(b)
        await _own_aaa(b, world, gw, 2, 32)                          # cash moves; the stream does not
        acct = await b.get_account()
        assert acct.cash < 10_000                                    # from this refresh, not the stream
        assert b.session.account_proof_reason() is None
        real = b.session._mono
        b.session._mono = lambda: real() + 241
        await b.get_account()                                        # silent stream: no entry proof
        assert "no account-time heartbeat in 240 s" in b.session.entry_blocks["account_proof"]
        assert any("no account-time heartbeat" in str(a) for a in alerts)
        # Risk ruling 28 Dec (option B, LIVE): at 241 s every write is refused, exits too,
        # without a latch; at 421 s with no write attempted it latches durably and pages
        assert b._all_writes_latch is None
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            b.session.require_write("submit", risk_reducing=True)
        assert b._all_writes_latch is None
        b.session._mono = lambda: real() + b.LIVE_REGIME_STALE_LATCH_S + 1
        b._live_regime_tick()
        assert b._all_writes_latch is not None and "proof went stale" in b._all_writes_latch
        with pytest.raises(BrokerError, match="proof went stale"):
            b.session.require_write("submit", risk_reducing=True)
        assert sum("every write held" in str(a) and "proof went stale" in str(a) for a in alerts) == 1
    run(go())


def test_knob_contract_details_unanswered_is_bounded(world, gw, monkeypatch):
    async def go():
        from stock_agent.ibkr import contracts as contracts_mod

        monkeypatch.setattr(contracts_mod, "REQUEST_TIMEOUT_S", 0.2)
        gw.behaviour.contract_details_unanswered = frozenset({"AAA"})
        b = make(world, gw, monkeypatch)
        await b.connect()
        with pytest.raises(TimeoutError):
            await contracts_mod.ConIdCache().us_equity_underlying(b.ib, "AAA")
    run(asyncio.wait_for(go(), 10))
