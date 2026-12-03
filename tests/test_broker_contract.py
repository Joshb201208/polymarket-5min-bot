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

    async def certify_option_opens(self, *roots: str) -> None:
        """Alpaca has no fee certification step before an option open."""

    real_money_epoch = False  # the implicit Alpaca book: managed_qty stays None (ruling 3)

    def foreign_buy(self, sym: str, qty: float, price: float) -> None:
        pytest.skip("Alpaca paper has no second order source in the fake")

    def foreign_trade(self, sym: str, side: str, qty: float, price: float) -> None:
        pytest.skip("Alpaca paper has no second order source in the fake")

    def silent_position(self, sym: str, qty: float, avg: float) -> None:
        pytest.skip("Alpaca paper has no second order source in the fake")


class IbkrDriver:
    name = "ibkr"

    def __init__(self, world, monkeypatch, tmp_path):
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
        from tests.fakes.ibkr import write_gateway_marker

        mode_file = write_gateway_marker(tmp_path / "ibkr-health")
        for k, v in {"BROKER": "ibkr", "IBKR_ACCOUNT": ACCOUNT, "IBKR_ALLOW_LIVE": "true",
                     "IBKR_HOST": "127.0.0.1", "IBKR_PORT": "4001", "IBKR_CLIENT_ID": "17",
                     "IBKR_GATEWAY_MODE_FILE": mode_file}.items():
            monkeypatch.setenv(k, v)
        self.broker = self._client()

    def _client(self):
        from stock_agent.ibkr.client import IbkrClient

        from stock_agent.config import Config  # the class; the world fixture patches it
        from tests.fakes.ibkr import client_kwargs, reads_account_before_writes, sync_ibkr_config

        sync_ibkr_config(self.monkeypatch, Config)
        client = IbkrClient(config=Config, ib=self._fake_ibkr(self.gw), **client_kwargs(self.gw, Config))
        reads_account_before_writes(client)   # the bot's pre-trade account refresh
        try:  # broker_execution's options desk, as the factory attaches it
            from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options
        except ImportError:
            pass
        else:
            attach_ibkr_options(client)
        return client

    def stock(self, sym: str, bid: float, ask: float) -> str:
        try:
            c = self.gw.stock(sym)
        except KeyError:
            c = self.gw.add_stock(sym)
        self.gw.price(c, bid, ask)
        return sym

    def _opt(self, sym: str):
        from tests.fakes.alpaca import parse_occ

        und, exp, kind, strike = parse_occ(sym)
        try:
            return self.gw.option(und, exp, strike, kind[0].upper())
        except KeyError:
            try:
                self.gw.stock(und)
            except KeyError:
                self.gw.add_stock(und)
            return self.gw.add_option(und, exp, strike, kind[0].upper())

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
        """A position the bot itself bought (M1: only the bot's own shares can be sold):
        IBKR shows it and the bot's journal and id map record its (prior-day) buy."""
        from datetime import datetime, timezone
        from types import SimpleNamespace

        con = self._any(sym)
        self.gw.seed_position(con, qty, avg)
        c, ref, perm = self.broker, f"ct-seed-{sym.lower()}", 880000 + len(sym)
        c.orders.record_intent(ref, client_id=c.settings.client_id, submitted_at=datetime(2026, 11, 2, tzinfo=timezone.utc),
                               qty=qty)
        c.orders.record_ids(ref, order_id=880, perm_id=perm)
        c.fills.record_execution(con, SimpleNamespace(
            execId=f"0000seed.{sym}", time=datetime(2026, 11, 2, 15, tzinfo=timezone.utc), acctNumber=ACCOUNT,
            side="BOT", shares=qty, price=avg, permId=perm, clientId=c.settings.client_id, orderId=880, cumQty=qty,
            orderRef=ref, liquidation=0))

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

    async def certify_option_opens(self, *roots: str) -> None:
        """The desk's scan-time fee certification (IbkrOptions.option_fee_bound) before an open."""
        from tests.ibkr_fee_cert import ready_for_opens_async

        await self.broker.connect()  # the desk certifies on a live session, before the send
        await ready_for_opens_async(self.monkeypatch, self.broker.options, self.gw, roots)

    real_money_epoch = True   # BROKER=ibkr is the live (real-money) epoch

    def _any(self, sym: str):
        return self._opt(sym) if len(sym) > 10 else self.gw.stock(sym)

    def foreign_buy(self, sym: str, qty: float, price: float) -> None:
        self.gw.manual_trade(self.gw.stock(sym), "BUY", qty, price)

    def foreign_trade(self, sym: str, side: str, qty: float, price: float) -> None:
        """Josh in TWS/mobile: clientId 0, permId 0, no orderRef (visible on the execution feed)."""
        self.gw.manual_trade(self._any(sym), side.upper(), qty, price)

    def silent_position(self, sym: str, qty: float, avg: float) -> None:
        """The position changes with no execution the API can see (e.g. filled on a past day)."""
        self.gw.seed_position(self._any(sym), qty, avg)


async def _maybe_close(broker) -> None:
    close = getattr(broker, "close", None)
    if close is not None:
        await close()


# IBKR-leg adapter gaps found by this suite, reported to the owners; non-strict so the
# suite turns green on its own when the fix lands (then delete the entry).
IBKR_GAPS: dict[str, str] = {}  # B1 (mleg legs) and B2 (midnight qty/status) fixed in feat/ibkr-equity 38913aa


@pytest.fixture(params=["alpaca", "ibkr"])
def d(request, world, monkeypatch, tmp_path):
    if request.param == "ibkr" and request.node.originalname in IBKR_GAPS:
        request.applymarker(pytest.mark.xfail(reason=IBKR_GAPS[request.node.originalname], strict=False))
    drv = AlpacaDriver(world) if request.param == "alpaca" else IbkrDriver(world, monkeypatch, tmp_path)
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
        await d.certify_option_opens("AAA")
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
        await d.certify_option_opens("AAA")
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


# ------------------------------------------- managed quantity (lead ruling 3)
# The bot manages only its journal quantity on a real-money epoch: manual adds are a
# watch-only excess on the same symbol, manual sells below the journal are operator closes,
# and stops/exits are sized to manageable_qty, never above what the broker holds.

def _ledger(d, tmp_path, alerts):
    from stock_agent import broker_epoch
    from tests.ledger_helpers import make_ledger

    led = make_ledger(tmp_path / "ledger", broker=d.broker, alerts=alerts, clock=d.clock.now)
    if d.real_money_epoch:
        t = d.clock.now()
        broker_epoch.stamp_new(led.store, "ibkr", t, previous={"broker": "alpaca", "until": t.isoformat()})
    return led


async def _bot_buy(d, sym, qty, n):
    o = await d.broker.submit_order(req(sym, "buy", qty, "limit", f"sa-{n:024d}", limit=50.05))
    await d.settle()
    done = await d.broker.wait_terminal(o.id, timeout_s=60)
    assert done.status == "filled"
    await d.settle(60)


def test_manual_add_on_a_bot_symbol_is_a_foreign_excess_not_watch_only(d, tmp_path):
    async def go():
        d.stock("BOT", 49.99, 50.01)
        led = _ledger(d, tmp_path, [])
        await _bot_buy(d, "BOT", 10, 101)
        h = (await led.refresh("first")).holding("BOT")
        if not d.real_money_epoch:
            assert h.managed_qty is None and h.manageable_qty == 10
            return
        assert h.managed_qty == 10 and h.manageable_qty == 10 and h.foreign_qty == 0
        d.foreign_trade("BOT", "buy", 5, 52.0)                      # Josh adds 5 by hand
        await d.settle(60)
        h = (await led.refresh("after add")).holding("BOT")
        assert h.qty == 15 and not h.watch_only
        assert h.managed_qty == 10 and h.manageable_qty == 10 and h.foreign_qty == 5
    run(go())


def test_manual_sell_below_the_journal_is_one_operator_close(d, tmp_path):
    from decimal import Decimal

    from stock_agent.ledger import DiffKind

    async def go():
        alerts: list = []
        d.stock("BOT", 49.99, 50.01)
        led = _ledger(d, tmp_path, alerts)
        await _bot_buy(d, "BOT", 10, 102)
        await led.refresh("first")
        d.foreign_trade("BOT", "sell", 4, 55.0)                     # Josh sells 4 bot shares
        await d.settle(60)
        snap = await led.refresh("after sell")
        h = snap.holding("BOT")
        assert h.qty == 6 and h.managed_qty == 6 and h.manageable_qty == 6 and h.foreign_qty == 0
        diffs = [x for x in snap.diffs if x.kind == DiffKind.MANAGED_QTY_REDUCED]
        assert len(diffs) == 1
        closes = h.meta.notes["manual_closes"]
        assert len(closes) == 1 and Decimal(closes[0]["qty"]) == 4 and Decimal(closes[0]["price"]) == 55
        keys = [a[3] for a in alerts if str(a[3] or "").startswith("state:manual_close:")]
        assert keys == [f"state:manual_close:{h.meta.position_id}:1"]
        # the protective stop is sized to manageable_qty and never exceeds the broker position
        pos = await d.broker.get_position("BOT")
        assert h.manageable_qty <= Decimal(str(pos.qty))
        st = await d.broker.submit_order(req("BOT", "sell", float(h.manageable_qty), "stop", "sa-stop-102",
                                             stop=45.00, tif="gtc"))
        assert st.qty == 6
        snap = await led.refresh("again")                           # no double booking
        assert snap.holding("BOT").managed_qty == 6
        assert not [x for x in snap.diffs if x.kind == DiffKind.MANAGED_QTY_REDUCED]
        assert len([a for a in alerts if str(a[3] or "").startswith("state:manual_close:")]) == 1
    if not d.real_money_epoch:
        pytest.skip("ruling 3 applies to the real-money epoch; the implicit Alpaca book is untracked")
    run(go())


def test_manual_sell_without_a_visible_execution_books_no_price(d, tmp_path):
    async def go():
        d.stock("BOT", 49.99, 50.01)
        led = _ledger(d, tmp_path, [])
        await _bot_buy(d, "BOT", 10, 103)
        await led.refresh("first")
        d.silent_position("BOT", 3, 50.01)
        await d.settle(60)
        h = (await led.refresh("short")).holding("BOT")
        assert h.managed_qty == 3 and h.manageable_qty == 3
        assert h.meta.notes["manual_closes"][0]["price"] is None
    if not d.real_money_epoch:
        pytest.skip("ruling 3 applies to the real-money epoch; the implicit Alpaca book is untracked")
    run(go())


def test_option_book_contracts_closed_outside_the_bot_cap_manageable_qty(d, tmp_path):
    from stock_agent.ledger import DiffKind
    from stock_agent.options_ledger import OptionsLedger
    from tests.options_ledger_support import WAVE1, open_filled

    async def go():
        led = _ledger(d, tmp_path, [])
        book = OptionsLedger(led.store, d.clock.now)
        open_filled(book, "call_debit_spread", qty=3)
        long_k, short_k = (x.contract for x in WAVE1["call_debit_spread"][2])
        d.seed(long_k, 3, 3.0)
        d.seed(short_k, -3, 1.0)
        d.foreign_trade(short_k, "buy", 2, 1.20)                    # Josh buys back 2 of the 3 short calls
        await d.settle(60)
        snap = await led.refresh("first")
        by = {x.occ_symbol: x for x in snap.legs}
        assert by[long_k].managed_qty == 3 and by[long_k].manageable_qty == 3
        assert by[short_k].qty == -1
        assert by[short_k].managed_qty == -3 and by[short_k].manageable_qty == -1
        assert [x for x in snap.diffs if x.kind == DiffKind.MANAGED_QTY_REDUCED and x.symbol == short_k]
    if not d.real_money_epoch:
        pytest.skip("ruling 3 applies to the real-money epoch; the implicit Alpaca book is untracked")
    run(go())
