"""Item (c): the IBKR stage 1 probe runs through the ordinary ExecutionEngine lifecycle:
a ledger intent owns it (client_order_id = the probe ref), the fill is booked, the GTC
stop is placed at once and verified, every failure pages, and an unknown send is never
re-queued. The broker's probe lane (prepare / drop / freeze) is stubbed on the fake
world's broker; the adapter side is covered in test_ibkr_probe_send.py.

Synthetic data only: round prices, 0000-padded refs.
"""

from __future__ import annotations

import asyncio

import pytest

from stock_agent.broker import BrokerError, OrderRequest
from stock_agent.ledger import IntentStatus, LedgerError, NewIntent
from tests.exec_helpers import make_engine

REF = "sa-probe-000000000001"


def run(c):
    return asyncio.run(c)


def _lane(eng, world, *, req=True):
    calls = {"prepare": 0, "drop": [], "freeze": []}
    ask = float(world.alpaca.quotes["SPYX"].ask)

    async def prepare_probe(*, quote):
        calls["prepare"] += 1
        if not req:
            return {"req": None, "reason": "no active stage 1 probe ticket", "ref": None}
        return {"req": OrderRequest(symbol="SPYX", side="buy", qty=1, type="limit", time_in_force="day",
                                    limit_price=round(ask, 2), client_order_id=REF, position_intent="buy_to_open"),
                "ref": REF, "reason": "1 SPYX", "not_after": eng.now().replace(hour=23)}
    eng.broker.prepare_probe = prepare_probe
    eng.broker.drop_probe_lane = calls["drop"].append
    eng.broker.freeze_entries = lambda key, why: calls["freeze"].append((key, why))
    return calls


async def _book(symbol):
    return None


def _setup(world, tmp_path, monkeypatch, **kw):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("SPYX", 30, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    return eng, _lane(eng, world, **kw)


def _crit(eng):
    return [t for s, t, _ in eng.alerts if s == "critical"]


def test_the_probe_is_owned_filled_and_stopped_by_the_ordinary_lifecycle(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.FILLED and res.filled_qty == 1
    it = eng.ledger.get_intent(res.intent_id)
    assert (it.client_order_id, it.origin, it.status) == (REF, "ibkr_probe", IntentStatus.FILLED)
    stops = [o for o in world.alpaca.open_orders("SPYX") if o.type == "stop" and o.side == "sell"]
    assert len(stops) == 1 and stops[0].time_in_force == "gtc" and stops[0].qty == 1   # at once, not next tick
    assert eng.ledger.open_position_meta("SPYX") is not None
    assert calls["drop"] == [REF] and calls["freeze"] == [] and _crit(eng) == []


def test_a_stop_that_cannot_be_placed_pages_and_freezes_entries(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    real = eng.broker.submit_order

    async def submit(req):
        if req.type == "stop":
            raise BrokerError("guard", "stop refused (test)")
        return await real(req)
    eng.broker.submit_order = submit
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.FILLED
    assert any("stop not in place" in t for t in _crit(eng))
    assert any("probe filled, stop not verified" in t for t in _crit(eng))
    assert [k for k, _ in calls["freeze"]] == ["probe_stop"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_a_failed_send_pages_and_is_never_requeued(world, tmp_path, monkeypatch, uncertain):
    eng, calls = _setup(world, tmp_path, monkeypatch)

    async def submit(req):
        raise BrokerError("guard", "IBKR stage 1 probe: ticket changed; not sent", uncertain=uncertain)
    eng.broker.submit_order = submit
    res = run(eng.run_ibkr_probe(_book))
    want = IntentStatus.AMBIGUOUS if uncertain else IntentStatus.REJECTED
    assert res.status == want and eng.ledger.get_intent(res.intent_id).status == want
    assert _crit(eng) and calls["drop"] == [REF]
    run(eng.resolve_pending())                      # not at the broker: stays unresolved, pages
    assert eng.ledger.get_intent(res.intent_id).status == want
    assert eng.ledger.due_intents(eng.now()) == []
    world.assert_no_orders()


def test_a_queued_probe_intent_is_never_sent_by_the_ordinary_buy_path(world, tmp_path, monkeypatch):
    eng, _ = _setup(world, tmp_path, monkeypatch)
    [iid] = eng.ledger.enqueue_intents([NewIntent(symbol="SPYX", side="buy", dedupe_key="ibkr-probe:x",
                                                  client_order_id=REF, origin="ibkr_probe")])
    [res] = run(eng.execute_due())
    assert res.code == "probe_lane_only" and eng.ledger.get_intent(iid).status == IntentStatus.SKIPPED
    world.assert_no_orders()


@pytest.mark.parametrize("item", [
    dict(client_order_id="sa-000000000000000000000001", origin="ibkr_probe"),
    dict(client_order_id=REF, origin="prescan"),
    dict(client_order_id=REF, origin="ibkr_probe", side="sell")])
def test_only_the_probe_may_carry_its_own_client_order_id(world, tmp_path, monkeypatch, item):
    eng, _ = _setup(world, tmp_path, monkeypatch)
    with pytest.raises(LedgerError, match="only for the IBKR probe"):
        eng.ledger.enqueue_intents([NewIntent(**{"symbol": "SPYX", "side": "buy", "dedupe_key": "k", **item})])


def test_no_prepared_probe_sends_nothing(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch, req=False)
    assert run(eng.run_ibkr_probe(_book)) is None and calls["prepare"] == 1
    assert eng.ledger.list_intents([IntentStatus.QUEUED, IntentStatus.SUBMITTING]) == []
    world.assert_no_orders()


def test_a_closed_entry_gate_never_reaches_the_broker(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 9, 32)                          # before open + 5
    world.price("SPYX", 30, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    calls = _lane(eng, world)
    assert run(eng.run_ibkr_probe(_book)) is None and calls["prepare"] == 0
    world.assert_no_orders()


def test_the_capital_lock_covers_the_probe_send_but_never_its_stop(world, tmp_path, monkeypatch):
    """As buy(): options cannot spend the probe's cash mid-send; protection never waits on it."""
    eng, _ = _setup(world, tmp_path, monkeypatch)
    eng._capital_lock = lock = asyncio.Lock()
    real, held = eng.broker.submit_order, {}

    async def submit(req):
        held[req.type] = lock.locked()
        return await real(req)
    eng.broker.submit_order = submit
    assert run(eng.run_ibkr_probe(_book)).filled_qty == 1
    assert held == {"limit": True, "stop": False} and not lock.locked()
