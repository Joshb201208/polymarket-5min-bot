"""IBKR-only live-money cases over FakeIbkr (brief I9, I17, I19, I22, I23; INTERFACES §10).
They skip until IbkrClient is on the branch. Synthetic account ids, round prices."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime

import pytest

from stock_agent.broker import BrokerError, OrderRequest
from tests.fakes import ET
from tests.fakes.ibkr import FakeGateway, FakeIbkr, client_kwargs, write_gateway_marker

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))

ACCOUNT = "U0000001"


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
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    return g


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

    return cls(config=Config, ib=FakeIbkr(gw), **client_kwargs(gw, Config))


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
        world.clock.advance(30)
        await asyncio.sleep(0)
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
