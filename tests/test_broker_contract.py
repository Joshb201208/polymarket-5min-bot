"""Broker contract suite: the SAME behavioural tests through the Broker protocol, run
against AlpacaClient over FakeAlpaca (HTTP) and IbkrClient over FakeIbkr.

Each test talks only to `d.broker` (the Broker protocol, notes/ibkr/INTERFACES.md §3)
and to a small driver `d` that moves the simulated market. Broker differences are read
from `broker.capabilities`, never from the broker name. The `ibkr` leg skips with a
reason until IbkrClient is on this branch. Synthetic symbols and round prices only.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime

import pytest

from stock_agent.broker import AlpacaClient, OrderRequest
from stock_agent.options_exec import close_legs, open_legs, order_body, read_fill
from tests.fakes import ET
from tests.fakes.alpaca import occ_symbol

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))

EXP = date(2026, 12, 18)
ACCOUNT = "U0000001"  # synthetic, live-style (no DU prefix): live is the target (I9)


class AlpacaDriver:
    name = "alpaca"

    def __init__(self, world):
        self.world = world
        self.clock = world.clock
        self.fake = world.alpaca
        self.broker = self._client()

    def _client(self):
        return AlpacaClient("https://paper-api.alpaca.markets", "k", "s")

    def stock(self, sym: str, bid: float, ask: float) -> str:
        self.fake.set_price(sym, round((bid + ask) / 2, 4), bid=bid, ask=ask)
        return sym

    def option(self, und: str, right: str, strike: float, bid: float, ask: float) -> str:
        kind = "call" if right == "C" else "put"
        sym = occ_symbol(und, EXP, kind, strike)
        if sym not in self.fake.contracts:
            self.fake.add_option_contract(und, EXP, kind, strike)
        self.fake.set_option_quote(sym, bid, ask)
        return sym

    def seed(self, sym: str, qty: float, avg: float) -> None:
        self.fake.seed_position(sym, qty, avg)

    def partial(self, sym: str, cid: str, chunks: list[float]) -> None:
        self.fake.script_partial_fills(sym, chunks)

    async def settle(self, seconds: float = 61) -> None:
        self.clock.advance(seconds)
        await asyncio.sleep(0)

    async def restart(self) -> None:
        await _maybe_close(self.broker)
        self.broker = self._client()

    def foreign_buy(self, sym: str, qty: float, price: float) -> None:
        pytest.skip("Alpaca paper has no second order source in the fake")


class IbkrDriver:
    name = "ibkr"

    def __init__(self, world, monkeypatch):
        try:
            from stock_agent.ibkr.client import IbkrClient  # noqa: F401
        except ImportError:
            pytest.skip("IbkrClient is not on this branch yet (ibkr_equity_broker_engineer)")
        from tests.fakes.ibkr import FakeGateway, FakeIbkr

        self.world = world
        self.clock = world.clock
        self.monkeypatch = monkeypatch
        self.gw = FakeGateway(world.clock, account=ACCOUNT, cash=100_000.0)
        self._fake_ibkr = FakeIbkr
        for k, v in {"BROKER": "ibkr", "IBKR_ACCOUNT": ACCOUNT, "IBKR_ALLOW_LIVE": "true",
                     "IBKR_HOST": "127.0.0.1", "IBKR_PORT": "4001", "IBKR_CLIENT_ID": "17"}.items():
            monkeypatch.setenv(k, v)
        self.broker = self._client()

    def _client(self):
        from stock_agent.ibkr.client import IbkrClient

        return IbkrClient(config=self.world.config, ib=self._fake_ibkr(self.gw))

    def stock(self, sym: str, bid: float, ask: float) -> str:
        try:
            c = self.gw.stock(sym)
        except KeyError:
            c = self.gw.add_stock(sym)
        self.gw.price(c, bid, ask)
        return sym

    def _opt(self, sym: str):
        from tests.fakes.alpaca import parse_occ

        p = parse_occ(sym)
        return self.gw.option(p["underlying"], p["expiration"], p["strike"], p["type"][0].upper())

    def option(self, und: str, right: str, strike: float, bid: float, ask: float) -> str:
        kind = "call" if right == "C" else "put"
        sym = occ_symbol(und, EXP, kind, strike)
        try:
            c = self.gw.option(und, EXP, strike, right)
        except KeyError:
            c = self.gw.add_option(und, EXP, strike, right)
        self.gw.price(c, bid, ask)
        return sym

    def seed(self, sym: str, qty: float, avg: float) -> None:
        c = self._opt(sym) if len(sym) > 10 else self.gw.stock(sym)
        self.gw.seed_position(c, qty, avg)

    def partial(self, sym: str, cid: str, chunks: list[float]) -> None:
        self.gw.script_partial_fills(cid, chunks)

    async def settle(self, seconds: float = 61) -> None:
        self.clock.advance(seconds)
        await asyncio.sleep(0)
        self.gw.pump()

    async def restart(self) -> None:
        await _maybe_close(self.broker)
        self.gw.restart()
        self.broker = self._client()

    def foreign_buy(self, sym: str, qty: float, price: float) -> None:
        self.gw.manual_trade(self.gw.stock(sym), "BUY", qty, price)


async def _maybe_close(broker) -> None:
    close = getattr(broker, "close", None)
    if close is not None:
        await close()


@pytest.fixture(params=["alpaca", "ibkr"])
def d(request, world, monkeypatch):
    drv = AlpacaDriver(world) if request.param == "alpaca" else IbkrDriver(world, monkeypatch)
    yield drv
    asyncio.run(_maybe_close(drv.broker))


def run(coro):
    return asyncio.run(coro)


def req(sym, side, qty, typ, cid, *, limit=None, stop=None, tif="day", intent=None):
    intent = intent or ("buy_to_open" if side == "buy" else "sell_to_close")
    return OrderRequest(symbol=sym, side=side, qty=qty, type=typ, time_in_force=tif, client_order_id=cid,
                        position_intent=intent, limit_price=limit, stop_price=stop)


# --------------------------------------------------------------------- account
def test_account_and_capabilities(d):
    async def go():
        acct = await d.broker.get_account()
        assert acct.equity > 0 and acct.cash > 0
        caps = d.broker.capabilities
        assert caps.combo_limit_sign == "debit_positive"
        assert caps.name == d.name  # reporting only; tests never branch on it
    run(go())


# --------------------------------------------------------------- stock orders
def test_limit_buy_fills_and_is_found_by_client_id(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        o = await d.broker.submit_order(req("AAA", "buy", 10, "limit", "ct-buy-1", limit=50.05))
        await d.settle()
        done = await d.broker.wait_terminal(o.id, timeout_s=120)
        assert done.status == "filled" and done.filled_qty == 10
        assert abs(done.filled_avg_price - 50.01) < 0.02
        pos = await d.broker.get_position("AAA")
        assert pos is not None and pos.qty == 10
        again = await d.broker.get_order_by_client_id("ct-buy-1")
        assert again is not None and again.id == done.id
    run(go())


def test_replace_then_cancel_a_resting_limit(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        o = await d.broker.submit_order(req("AAA", "buy", 5, "limit", "ct-rest-1", limit=45.00))
        await d.settle(5)
        r = await d.broker.replace_order(o.id, limit_price=46.00)
        assert r.limit_price == 46.00
        await d.broker.cancel_order(r.id)
        await d.settle(5)
        done = await d.broker.wait_terminal(r.id, timeout_s=60)
        assert done.status == "canceled" and done.filled_qty == 0
        assert await d.broker.get_position("AAA") is None
    run(go())


def test_partial_fill_then_cancel_keeps_filled_qty(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        d.partial("AAA", "ct-part-1", [4, 0, 0, 0])
        o = await d.broker.submit_order(req("AAA", "buy", 10, "limit", "ct-part-1", limit=50.05))
        await d.settle()
        await d.broker.cancel_order(o.id)
        await d.settle(5)
        done = await d.broker.wait_terminal(o.id, timeout_s=60)
        assert done.status == "canceled" and done.filled_qty == 4
        pos = await d.broker.get_position("AAA")
        assert pos is not None and pos.qty == 4
    run(go())


def test_resting_stop_triggers_on_a_drop(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        d.seed("AAA", 10, 50.0)
        o = await d.broker.submit_order(req("AAA", "sell", 10, "stop", "ct-stop-1", stop=48.00, tif="gtc"))
        await d.settle(5)
        assert (await d.broker.get_order(o.id)).status in ("new", "accepted", "held", "pending_new")
        d.stock("AAA", 47.90, 47.95)
        await d.settle()
        done = await d.broker.wait_terminal(o.id, timeout_s=60)
        assert done.status == "filled" and done.filled_qty == 10
        assert await d.broker.get_position("AAA") is None
    run(go())


def test_fractional_quantity_follows_capability(d):
    async def go():
        from stock_agent.broker import BrokerError

        d.stock("AAA", 49.99, 50.01)
        r = req("AAA", "buy", 0.5, "limit", "ct-frac-1", limit=50.05)
        if d.broker.capabilities.fractional_shares:
            pytest.skip("broker accepts fractional shares")
        with pytest.raises(BrokerError):
            await d.broker.submit_order(r)
    run(go())


# --------------------------------------------------------------- multi-leg
def _put_spread(d):
    short = d.option("AAA", "P", 50, 2.00, 2.10)
    long_ = d.option("AAA", "P", 45, 0.80, 0.90)
    return short, long_


def test_credit_spread_opens_with_negative_limit_and_closes_with_positive(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        short, long_ = _put_spread(d)
        legs = open_legs([(short, "sell", 1), (long_, "buy", 1)])
        body = order_body(legs, 1, -1.05, "ct-cs-open", expect="credit")
        o = await d.broker.submit_raw_order(body)
        await d.settle()
        done = await d.broker.wait_terminal(o.id, timeout_s=120)
        assert done.status == "filled"
        fill = read_fill(done, legs)
        assert fill.units == 1 and not fill.imbalanced
        assert fill.net is not None and fill.net <= -1.05  # a credit of at least 1.05
        pos = {p.symbol: p.qty for p in await d.broker.get_positions()}
        assert pos[short] == -1 and pos[long_] == 1
        # close: buy the spread back for a debit (positive limit)
        d.option("AAA", "P", 50, 1.00, 1.10)
        d.option("AAA", "P", 45, 0.30, 0.40)
        cl = close_legs(legs)
        c = await d.broker.submit_raw_order(order_body(cl, 1, 0.90, "ct-cs-close", expect="debit"))
        await d.settle()
        cdone = await d.broker.wait_terminal(c.id, timeout_s=120)
        assert cdone.status == "filled"
        cf = read_fill(cdone, cl)
        assert cf.net is not None and 0 < cf.net <= 0.90
        assert {p.symbol for p in await d.broker.get_positions() if p.is_option} == set()
    run(go())


def test_leg_fills_are_activities_with_order_id(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        short, long_ = _put_spread(d)
        legs = open_legs([(short, "sell", 1), (long_, "buy", 1)])
        o = await d.broker.submit_raw_order(order_body(legs, 1, -1.05, "ct-cs-act", expect="credit"))
        await d.settle()
        done = await d.broker.wait_terminal(o.id, timeout_s=120)
        # the desk engine's query (_prove_leg_fills): the parent id, then each leg id
        ids = [i for i in dict.fromkeys([done.id, *(lg.id for lg in (done.legs or ()))]) if i]
        acts = [a for oid in ids for a in await d.broker.get_activities(("FILL",), order_id=oid)
                if a.get("order_id") in ids]
        by_sym = {a["symbol"]: a for a in acts}
        assert set(by_sym) == {short, long_}  # combo parent executions are not activities
        assert by_sym[short]["side"].startswith("sell") and by_sym[long_]["side"].startswith("buy")
        if d.broker.capabilities.real_commissions:
            assert all(a.get("commission") is not None for a in acts)
    run(go())


# ---------------------------------------------------------------- exercise
def test_exercise_long_call_delivers_shares_next_session(d):
    async def go():
        d.stock("AAA", 59.99, 60.01)
        call = d.option("AAA", "C", 50, 9.90, 10.10)
        d.seed(call, 1, 9.0)
        await d.broker.exercise(call)
        d.clock.set_et(2026, 11, 24, 9, 45)
        await d.settle(5)
        pos = {p.symbol: p.qty for p in await d.broker.get_positions()}
        assert pos.get("AAA") == 100 and call not in pos
    run(go())


# ------------------------------------------------------- restart and reconcile
def test_reconcile_after_restart_finds_orders_positions_and_ids(d):
    async def go():
        d.stock("AAA", 49.99, 50.01)
        await d.broker.submit_order(req("AAA", "buy", 3, "limit", "ct-rs-fill", limit=50.05))
        rest = await d.broker.submit_order(req("AAA", "buy", 2, "limit", "ct-rs-rest", limit=40.00, tif="gtc"))
        await d.settle()
        await d.restart()
        found = await d.broker.get_order_by_client_id("ct-rs-rest")
        assert found is not None and found.status not in ("filled", "canceled", "rejected")
        assert found.id == rest.id or rest.id.startswith("pending:")
        open_ids = {o.client_order_id for o in await d.broker.list_orders("open")}
        assert "ct-rs-rest" in open_ids and "ct-rs-fill" not in open_ids
        filled = await d.broker.get_order_by_client_id("ct-rs-fill")
        assert filled is not None and filled.status == "filled"
        pos = await d.broker.get_position("AAA")
        assert pos is not None and pos.qty == 3
    run(go())


def test_restart_across_midnight_keeps_fills_from_the_journal(d):
    """IB Gateway re-serves executions only since midnight (capabilities.activities_history_days=0),
    so yesterday's fills must come from the adapter's durable fill journal (INTERFACES §10 g)."""
    async def go():
        d.stock("AAA", 49.99, 50.01)
        o = await d.broker.submit_order(req("AAA", "buy", 3, "limit", "ct-mid-1", limit=50.05))
        await d.settle()
        done = await d.broker.wait_terminal(o.id, timeout_s=60)
        d.clock.set_et(2026, 11, 24, 9, 0)
        await d.restart()
        acts = [a for a in await d.broker.get_activities(("FILL",)) if a.get("order_id") == done.id]
        assert sum(float(a["qty"]) for a in acts) == 3
        again = await d.broker.get_order_by_client_id("ct-mid-1")
        assert again is not None and again.status == "filled"
    run(go())


def test_foreign_buy_in_a_held_symbol_is_watch_only(d):
    """A manual buy of a symbol the bot holds nets into the broker position (IBKR nets per
    contract); the bot's journal quantity is unchanged and nothing is sent (I22)."""
    async def go():
        d.stock("AAA", 49.99, 50.01)
        o = await d.broker.submit_order(req("AAA", "buy", 3, "limit", "ct-own-1", limit=50.05))
        await d.settle()
        await d.broker.wait_terminal(o.id, timeout_s=60)
        d.foreign_buy("AAA", 5, 50.0)
        pos = await d.broker.get_position("AAA")
        assert pos is not None and pos.qty == 8  # the broker position is the netted total
        acts = await d.broker.get_activities(("FILL",))
        foreign = [a for a in acts if a.get("foreign")]
        assert [float(a["qty"]) for a in foreign] == [5]
        assert await d.broker.list_orders("open") == []
    run(go())
