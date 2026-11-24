"""OptionsManager.reconcile_before_open: a fresh broker check in the same evaluation as the open."""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

from stock_agent.broker import BrokerError
from stock_agent.options_book import StructState
from stock_agent.research_schemas import Direction
from tests.fakes import occ_symbol
from tests.options_support import EXP, StubGate, make_manager, requote, seed_chain

C100 = occ_symbol("AAA", EXP, "call", 100)
C105 = occ_symbol("AAA", EXP, "call", 105)
ZEXP = date(2026, 12, 18)
ZP50 = occ_symbol("ZZZ", ZEXP, "put", 50)


def run(coro):
    return asyncio.run(coro)


def _opened(world, tmp_path, **kw):
    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_chain(world)
    gate = StubGate()
    gate.set("AAA", Direction.BUY, 8)
    m = make_manager(world, tmp_path, gate=gate, **kw)
    out = run(m.scan())
    assert out[0].opened, out
    return m, m.get(out[0].opened)


def _foreign_short_put(world):
    a = world.alpaca
    world.price("ZZZ", 50.0, spread=0.02)
    a.add_option_contract("ZZZ", ZEXP, "put", 50, open_interest=1000)
    a.set_option_quote(ZP50, 1.95, 2.05)
    a.seed_position(ZP50, -1, 2.0)


def _option_orders(world):
    return [r for r in world.orders_sent() if (r.json or {}).get("order_class") == "mleg"
            or len(str((r.json or {}).get("symbol", ""))) > 10]


def test_clean_book_passes(world, tmp_path):
    m, _ = _opened(world, tmp_path)
    assert run(m.reconcile_before_open("AAA")) is None
    assert run(m.reconcile_before_open("aaa")) is None


def test_unknown_option_position_anywhere_vetoes_without_touching_the_book(world, tmp_path):
    m, st = _opened(world, tmp_path)
    run(m.reconcile())
    _foreign_short_put(world)  # appears after the last reconcile
    before = [(s.id, s.state) for s in m.structures]
    why = run(m.reconcile_before_open("AAA"))
    assert why and ZP50 in why and "book 0, broker -1" in why
    assert [(s.id, s.state) for s in m.structures] == before  # read-only
    assert "options.preopen_veto" in m.journal.kinds()


def test_book_leg_missing_at_broker_vetoes(world, tmp_path):
    m, st = _opened(world, tmp_path)
    world.alpaca.positions.pop(C105)
    why = run(m.reconcile_before_open("AAA"))
    assert why and C105 in why


def test_foreign_working_option_order_vetoes(world, tmp_path):
    m, _ = _opened(world, tmp_path)
    world.alpaca.submit({"symbol": C100, "side": "buy", "qty": "1", "type": "limit", "limit_price": "0.05",
                         "time_in_force": "day", "position_intent": "buy_to_open", "client_order_id": "manual-1"})
    why = run(m.reconcile_before_open("AAA"))
    assert why and "working option order" in why


def test_own_working_close_order_is_known(world, tmp_path):
    m, st = _opened(world, tmp_path)
    cid = f"sa-opt-close-{st.id[-12:]}-0-abc"
    world.alpaca.submit({"order_class": "mleg", "qty": str(st.qty), "type": "limit", "limit_price": "-9.00",
                         "time_in_force": "day", "client_order_id": cid,
                         "legs": [{"symbol": C100, "side": "sell", "ratio_qty": "1", "position_intent": "sell_to_close"},
                                  {"symbol": C105, "side": "buy", "ratio_qty": "1", "position_intent": "buy_to_close"}]})
    st.state = StructState.CLOSING.value
    st.close_client_id = cid
    assert run(m.reconcile_before_open("AAA")) is None


def test_pending_open_partial_fill_is_allowed(world, tmp_path):
    m, st = _opened(world, tmp_path)
    st.state = StructState.PENDING.value
    st.qty += 1  # the broker holds less than the pending order asks for
    assert run(m.reconcile_before_open("AAA")) is None
    st.qty -= 2  # now the broker holds more than the order could have filled
    assert run(m.reconcile_before_open("AAA")) is not None


def test_stock_position_must_match_the_stock_book(world, tmp_path):
    m, _ = _opened(world, tmp_path)
    book = {"AAA": SimpleNamespace(qty=100)}
    m._snapshot = lambda: SimpleNamespace(holding=lambda s: book.get(s))
    why = run(m.reconcile_before_open("AAA"))
    assert why and "AAA shares: book 100, broker 0" in why
    world.alpaca.seed_position("AAA", 100, 100.0)
    assert run(m.reconcile_before_open("AAA")) is None
    world.alpaca.seed_position("BBB", 7, 10.0)  # another name's stock is not this open's business
    assert run(m.reconcile_before_open("AAA")) is None


def test_unreadable_stock_book_vetoes(world, tmp_path):
    m, _ = _opened(world, tmp_path)

    def boom(_s):
        raise RuntimeError("ledger locked")

    m._snapshot = lambda: SimpleNamespace(holding=boom)
    assert "stock book for AAA unreadable" in run(m.reconcile_before_open("AAA"))


def test_broker_outage_fails_closed_and_nothing_opens(world, tmp_path):
    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_chain(world)
    gate = StubGate()
    gate.set("AAA", Direction.BUY, 8)
    m = make_manager(world, tmp_path, gate=gate)

    async def down(*a, **k):
        raise BrokerError("network", "connection reset")

    for name in ("get_positions", "list_orders"):
        real = getattr(m.broker, name)
        setattr(m.broker, name, down)
        why = run(m.reconcile_before_open("AAA"))
        assert why and why.startswith("pre-open check failed closed") and "connection reset" not in why
        setattr(m.broker, name, real)

    # the contract options_engineer wires into _desk_open: veto first, then no order is sent
    async def guarded_open():
        async with m._lock:
            veto = await m._reconcile_before_open_locked("AAA")
        if veto:
            return veto
        return await m.scan()

    m.broker.get_positions = down
    assert str(run(guarded_open())).startswith("pre-open check failed closed")
    assert _option_orders(world) == []


def test_exits_are_unaffected_by_a_veto(world, tmp_path):
    m, st = _opened(world, tmp_path)
    _foreign_short_put(world)
    assert run(m.reconcile_before_open("AAA")) is not None
    world.clock.advance(minutes=30)
    world.price("AAA", 104, spread=0.02)
    value = st.entry_debit + 0.6 * (5 - st.entry_debit)
    requote(world, C105, 2.0)
    requote(world, C100, 2.0 + value)
    res = run(m.monitor())
    assert any(e[0] == st.id and e[1] == "profit_target" for e in res.exits), res
    assert st.st is StructState.CLOSED
