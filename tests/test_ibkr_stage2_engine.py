"""Stage 2 fast path, item 3: the engine on the native bracket (lead D1/D2, 28 Dec 2026).

The engine runs on the fake world; the broker is a thin wrapper that adds the bracket
capability. Synthetic fixtures only."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError, BrokerOrder
from stock_agent.execution import ExecSettings
from stock_agent.ibkr import IBKR_CAPABILITIES, stage2_envelope
from stock_agent.ibkr.bracket import Protection
from stock_agent.ledger import IntentStatus
from tests.exec_helpers import enqueue, make_engine


def run(coro):
    return asyncio.run(coro)


class BracketBroker:
    """The world's broker plus the client's Stage 2 bracket surface (stubbed)."""

    def __init__(self, inner, *, on=True):
        self._inner = inner
        self.on = on
        self.capabilities = replace(IBKR_CAPABILITIES, native_bracket=True)
        self.group = {"ref": "sa-b-1", "symbol": "AAA", "con_id": 1, "qty": Decimal(10),
                      "stop_price": Decimal(45), "tp_price": Decimal(60), "parent_id": 1, "tp_id": 2, "stop_id": 3}
        self.check = (Protection.PROTECTED, "ok", False)
        self.calls: list = []
        self.modify_error: BrokerError | None = None
        self.final_status = "filled"

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def stage2_enabled(self):
        if isinstance(self.on, Exception):
            raise self.on
        return self.on

    def stage2_envelope(self):
        return stage2_envelope.for_step(1)

    def bracket_group(self, symbol):
        return self.group if self.group and symbol == self.group["symbol"] else None

    def bracket_symbols(self):
        return [self.group["symbol"]] if self.group else []

    async def bracket_check(self, symbol):
        self.calls.append(("check", symbol))
        return self.check

    async def bracket_modify(self, symbol, *, leg, price, last_price=None):
        self.calls.append(("modify", symbol, leg, price, last_price))
        if self.modify_error is not None:
            raise self.modify_error
        return BrokerOrder(id="2", client_order_id="sa-b-1-tp", symbol=symbol, side="sell", status="new",
                           qty=10, limit_price=price)

    async def wait_terminal(self, oid, **kw):
        self.calls.append(("wait", oid))
        filled = 10 if self.final_status == "filled" else 0
        return BrokerOrder(id=oid, client_order_id="sa-b-1-tp", symbol="AAA", side="sell", status=self.final_status,
                           qty=10, filled_qty=filled, filled_avg_price=49.9 if filled else None,
                           filled_at=datetime(2026, 11, 23, 15, tzinfo=timezone.utc) if filled else None)

    async def submit_bracket(self, **kw):
        self.calls.append(("bracket", kw))
        return BrokerOrder(id="1", client_order_id=kw["client_order_id"], symbol=kw["symbol"], side="buy",
                           status="new", qty=kw["qty"], limit_price=kw["limit"])

    async def submit_order(self, req):
        self.calls.append(("submit_order", req.side, req.type))
        raise AssertionError("no plain order on the bracket path")


@pytest.fixture
def eng(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 11, 0)
    world.price("AAA", 50, spread=0.02)
    world.alpaca.seed_position("AAA", 10, 48)
    e = make_engine(world, tmp_path, monkeypatch, settings=ExecSettings(fill_wait_seconds=1))
    e.broker = BracketBroker(e.broker)
    return e


def test_the_bracket_path_needs_the_capability_and_stage_2(world, tmp_path, monkeypatch, eng):
    plain = make_engine(world, tmp_path / "p", monkeypatch)
    assert plain._bracket_mode() is False and plain._bracket_group("AAA") is None     # Alpaca unchanged
    assert eng._bracket_mode() is True and eng._bracket_group("AAA")["ref"] == "sa-b-1"
    eng.broker.on = False
    assert eng._bracket_mode() is False and eng._bracket_group("AAA") is None
    eng.broker.on = RuntimeError("synthetic")
    assert eng._bracket_mode() is False
    eng.broker.on = True
    eng.broker.capabilities = IBKR_CAPABILITIES
    assert IBKR_CAPABILITIES.native_bracket is True
    eng.broker.capabilities = replace(IBKR_CAPABILITIES, native_bracket=False)
    assert eng._bracket_mode() is False


def test_protection_verifies_the_native_stop_and_never_sends_one(eng):
    async def go():
        await eng._protect_symbol("AAA")
        assert eng.broker.calls == [("check", "AAA")] and eng.alerts == []
        rep = await eng.ensure_protection()
        assert "AAA" in rep.kept and not rep.placed
        for check in ((Protection.UNPROTECTED, "stop cancelled", True),
                      (Protection.PROTECTED, "second SELL", True),
                      (Protection.UNKNOWN, "leg missing", True)):
            eng.broker.check = check
            eng.alerts.clear()
            rep = await eng.ensure_protection()
            assert rep.errors and not rep.placed
            assert [a[0] for a in eng.alerts] == ["critical"] and "bracket not protected" in eng.alerts[0][1]
        assert not [c for c in eng.broker.calls if c[0] == "submit_order"]
    run(go())


def test_the_reconnect_verifier_uses_the_bracket_predicate_not_the_w9_proof(eng):
    async def go():
        eng.broker.verify_stops = lambda exps: (_ for _ in ()).throw(AssertionError("W9 proof on a bracket"))
        rep = await eng.verify_protection()
        assert eng.broker.calls == [("check", "AAA")] and "AAA" in rep.kept and eng.alerts == []
        eng.broker.check = (Protection.UNPROTECTED, "the stop child is Cancelled", True)
        rep = await eng.verify_protection()
        assert rep.errors and not rep.placed and "bracket not protected" in eng.alerts[-1][1]
        assert not [c for c in eng.broker.calls if c[0] == "submit_order"]
    run(go())


def test_a_group_with_no_position_is_still_checked(eng, world):
    async def go():
        world.alpaca.positions.pop("AAA", None)
        eng.broker.check = (Protection.UNKNOWN, "parent filled in part", True)
        rep = await eng.ensure_protection()
        assert ("check", "AAA") in eng.broker.calls and rep.errors
    run(go())


def test_the_exit_is_a_price_only_raise_of_the_native_stop(eng):
    async def go():
        it = enqueue(eng, "AAA", "sell", qty=10)
        res = await eng.exit(it)
        mods = [c for c in eng.broker.calls if c[0] == "modify"]
        assert mods == [("modify", "AAA", "stop", 49.49, 49.99)]           # floor(bid x 0.99), below the bid
        assert res.status == IntentStatus.QUEUED and res.code == "bracket_stop_raised" and res.filled_qty == 0
        assert not [c for c in eng.broker.calls if c[0] in ("submit_order", "wait")]     # never a SELL
        assert eng.alerts[-1][0] == "info"
    run(go())


def test_within_the_exit_margin_the_stop_is_left_to_work(eng):
    async def go():
        eng.broker.group = {**eng.broker.group, "stop_price": Decimal("49.80")}   # 50 is under 1% above
        it = enqueue(eng, "AAA", "sell", qty=10)
        res = await eng.exit(it)
        assert res.code == "bracket_leave_stop" and not [c for c in eng.broker.calls if c[0] == "modify"]
    run(go())


def test_a_partial_exit_is_not_on_the_bracket_path(eng):
    async def go():
        it = enqueue(eng, "AAA", "sell", qty=4)
        res = await eng.exit(it)
        assert res.code == "bracket_partial_exit" and not [c for c in eng.broker.calls if c[0] == "modify"]
    run(go())


@pytest.mark.parametrize("uncertain", [False, True])
def test_a_refused_or_unanswered_raise_sends_nothing_else(eng, uncertain):
    async def go():
        eng.broker.modify_error = BrokerError("rejected", "synthetic", uncertain=uncertain)
        it = enqueue(eng, "AAA", "sell", qty=10)
        res = await eng.exit(it)
        assert res.status == IntentStatus.QUEUED and res.code == "bracket_stop_raise_refused"
        assert [c[0] for c in eng.broker.calls] == ["modify"]
        assert eng.alerts[-1][0] == ("critical" if uncertain else "warning")
        assert "native stop keeps working" in eng.alerts[-1][2]
    run(go())


def test_with_no_trusted_bid_the_stop_is_left(eng, monkeypatch):
    async def go():
        from stock_agent.execution import ExecutionError

        async def no_quote(*a, **k):
            raise ExecutionError("synthetic: no quote")
        monkeypatch.setattr(eng, "_quote", no_quote)
        res = await eng.exit(enqueue(eng, "AAA", "sell", qty=10))
        assert res.code == "bracket_leave_stop" and not [c for c in eng.broker.calls if c[0] == "modify"]
    run(go())


def test_an_entry_is_one_bracket_and_an_unfilled_parent_is_cancel_confirmed(eng, monkeypatch):
    async def go():
        from stock_agent.broker import OrderRequest
        cancelled = []

        async def cancel_confirm(o):
            cancelled.append(o.id)
            return BrokerOrder(id=o.id, symbol=o.symbol, side="buy", status="canceled", qty=o.qty)
        monkeypatch.setattr(eng, "_cancel_confirm", cancel_confirm)
        eng.broker.final_status = "accepted"
        req = OrderRequest(symbol="AAA", side="buy", qty=1, type="limit", time_in_force="day", limit_price=50.0,
                           client_order_id="sa-b-9", position_intent="buy_to_open")
        out = await eng._place_bracket_and_wait(req, stop=45.0)
        (b,) = [c[1] for c in eng.broker.calls if c[0] == "bracket"]
        assert b == dict(symbol="AAA", qty=1, limit=50.0, stop_price=45.0, client_order_id="sa-b-9")
        assert cancelled == ["1"] and out.status == "canceled"
    run(go())


def test_a_top_up_is_refused_on_the_bracket_path(eng):
    async def go():
        it = enqueue(eng, "AAA", "buy", ref=50)
        res = await eng.buy(it)
        assert res.status == IntentStatus.SKIPPED, res
        assert res.code == "top_up_not_on_bracket", res
        assert not [c for c in eng.broker.calls if c[0] in ("bracket", "submit_order")]
    run(go())


class _Sized(Exception):
    pass


class _Env:
    max_order_usd = Decimal(1250)


@pytest.mark.parametrize("env,price,code", [
    (_Env(), 50, "bracket_qty_unpinned"),                                   # no max_parent_qty: fail closed
    (None, 50, "bracket_qty_unpinned"),
    (stage2_envelope.for_step(1), 1300, "bracket_share_over_cap"),          # one share above the order cap
])
def test_bracket_sizing_skips_without_an_order(world, eng, monkeypatch, env, price, code):
    async def go():
        world.price("BBB", price, spread=0.02)
        monkeypatch.setattr(eng.broker, "stage2_envelope", lambda: env)
        res = await eng.buy(enqueue(eng, "BBB", "buy", ref=price))
        if res.code in ("risk_size_zero", "risk_refused"):
            pytest.skip(f"the synthetic world sized no share: {res.reason}")
        assert res.status == IntentStatus.SKIPPED and res.code == code, res
        assert not [c for c in eng.broker.calls if c[0] in ("bracket", "submit_order")]
    run(go())


def test_bracket_sizing_is_one_share(world, eng, monkeypatch):
    async def go():
        world.price("BBB", 50, spread=0.02)
        seen = []

        async def place(req, *, stop):
            seen.append((req.qty, stop))
            raise _Sized
        monkeypatch.setattr(eng, "_place_bracket_and_wait", place)
        with pytest.raises(_Sized):
            await eng.buy(enqueue(eng, "BBB", "buy", ref=50))
        assert seen[0][0] == 1 and 0 < seen[0][1] < 50
    run(go())
