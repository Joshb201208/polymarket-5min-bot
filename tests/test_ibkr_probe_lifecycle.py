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
    # risk on 3179d2b (6): no epoch = no proof; the stub's epoch follows its generation
    eng.broker.coverage_epoch = lambda: f"e0:{getattr(eng.broker, 'connection_generation', 0)}"
    eng.broker.probe_event_mark = lambda: 0         # tester q4 on 3179d2b: no mark = no proof
    calls["verify"], calls["proof"] = [], None      # proof: None = derive from the fake world

    async def verify_probe_stop(symbol, stop_price=None):
        """Stand-in for the adapter's strict proof (tested in test_ibkr_probe_stop_proof.py)."""
        calls["verify"].append(symbol)
        calls.setdefault("stop_price", []).append(stop_price)
        if calls["proof"] is not None:
            return calls["proof"] or None
        stops = [o for o in world.alpaca.open_orders(symbol) if o.type == "stop" and o.side == "sell"]
        ok = len(stops) == 1 and stops[0].time_in_force == "gtc" and stops[0].qty == 1
        return None if ok else f"{len(stops)} stop(s)"
    eng.broker.verify_probe_stop = verify_probe_stop

    # B2 (risk on 39a8d78 (ii)): the engine binds the stop grant to the adapter's OWN fill
    # evidence and opens the adapter's trusted lane; the stub derives both from the fake
    # world's order (synthetic ids). The adapter side: test_ibkr_hold_all_writes.py (B2).
    def probe_fill_evidence(ref):
        from decimal import Decimal
        o = next(o for o in world.alpaca.orders.values() if o.client_order_id == ref)
        if o.status != "filled" or o.filled_avg_price is None:
            raise RuntimeError("no own execution for the probe (stub)")
        return {"ref": ref, "order_id": 1, "client_id": 0, "con_id": 1, "gen": 0,
                "exec_ids": ["0000e1"], "qty": Decimal(str(o.filled_qty)),
                "price": Decimal(str(o.filled_avg_price)), "epoch": eng.broker.coverage_epoch()}
    eng.broker.probe_fill_evidence = probe_fill_evidence
    calls["lane"] = []

    import contextlib

    @contextlib.contextmanager
    def probe_stop_lane(ref, *, stop_price, fill_price=None, binding=None):
        calls["lane"].append((ref, stop_price, fill_price, binding))
        yield
    eng.broker.probe_stop_lane = probe_stop_lane
    # B2 (Risk refinement 4 Dec (3)): Stage 1 never arms on a broker without the all-writes
    # hold; the production adapter has it (IbkrClient.hold_all_writes), the stub records it
    calls["held"] = []
    eng.broker.hold_all_writes = calls["held"].append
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
    assert calls["verify"] == ["SPYX"] and eng.unproven_probes() == []        # strict proof recorded
    assert calls["stop_price"] and float(calls["stop_price"][0]) > 0     # the recorded stop is what IBKR must show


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
    # risk ruling 1 (3:16 PM): the stop may still exist; no absence claim, the strict incident page
    assert any("IBKR probe incident" in t for t in _crit(eng))
    assert not any("not in place" in t or "could not be placed" in b for _s, t, b in eng.alerts)
    assert any("probe filled, stop not verified" in t for t in _crit(eng))
    # F-q2: the strict-incident helper also freezes (same idempotent key); only probe_stop, at least once
    assert calls["freeze"] and {k for k, _ in calls["freeze"]} == {"probe_stop"}
    assert [it.client_order_id for it in eng.unproven_probes()] == [REF]      # durable: entries stay frozen


_NO_HOOK = object()


def _raise_hook():
    raise RuntimeError("synthetic handoff hook failure")


# B10 Risk 8 / M10 (lead ruling): "nothing is at IBKR" (REJECTED) only when probe_handed() is
# exactly False AND the error is a known rejection; a missing hook, None, a non-bool or a
# raising hook is unknown (AMBIGUOUS)
@pytest.mark.parametrize("uncertain,handed,want", [
    (False, _NO_HOOK, IntentStatus.AMBIGUOUS), (False, False, IntentStatus.REJECTED),
    (False, None, IntentStatus.AMBIGUOUS), (False, 0, IntentStatus.AMBIGUOUS),
    (False, "False", IntentStatus.AMBIGUOUS), (False, _raise_hook, IntentStatus.AMBIGUOUS),
    (True, _NO_HOOK, IntentStatus.AMBIGUOUS), (True, False, IntentStatus.AMBIGUOUS),
    (True, None, IntentStatus.AMBIGUOUS)],
    ids=["no-hook", "hook-False", "hook-None", "hook-0", "hook-str", "hook-raises",
         "uncertain-no-hook", "uncertain-hook-False", "uncertain-hook-None"])
def test_a_failed_send_pages_and_is_never_requeued(world, tmp_path, monkeypatch, uncertain, handed, want):
    eng, calls = _setup(world, tmp_path, monkeypatch)

    async def submit(req):
        raise BrokerError("guard", "IBKR stage 1 probe: ticket changed; not sent", uncertain=uncertain)
    eng.broker.submit_order = submit
    if handed is not _NO_HOOK:
        eng.broker.probe_handed = handed if callable(handed) else (lambda: handed)
    res = run(eng.run_ibkr_probe(_book))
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


def test_no_strict_proof_means_not_protected_and_entries_stay_frozen(world, tmp_path, monkeypatch):
    """Risk (1)/(6): a stop the broker cannot prove working (e.g. raw PendingSubmit) is
    "not yet protected": page + freeze, and the ordinary buy path is held durably."""
    eng, calls = _setup(world, tmp_path, monkeypatch)
    calls["proof"] = "the stop is not proven working (raw PendingSubmit)"
    assert run(eng.run_ibkr_probe(_book)).filled_qty == 1
    assert any("stop not verified" in t for t in _crit(eng)) and calls["freeze"]
    assert [it.client_order_id for it in eng.unproven_probes()] == [REF]
    [iid] = eng.ledger.enqueue_intents([NewIntent(symbol="SPYX", side="buy", dedupe_key="k2", origin="prescan")])
    [res] = run(eng.execute_due())
    assert res.status == IntentStatus.QUEUED and "without a proven stop" in res.reason


def test_a_broker_without_the_strict_proof_never_proves_the_probe(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)
    del eng.broker.verify_probe_stop
    assert run(eng.run_ibkr_probe(_book)).filled_qty == 1
    assert any("stop not verified" in t for t in _crit(eng)) and eng.unproven_probes()


def test_a_crash_after_the_fill_is_booked_re_pages_and_freezes_on_the_next_boot(world, tmp_path, monkeypatch):
    """Risk (c): the unproven state is the ledger (no proof record), so a new engine (a
    restart) re-verifies every cycle: frozen and paged until the strict proof holds."""
    eng, calls = _setup(world, tmp_path, monkeypatch)
    calls["proof"] = "no stop yet"
    run(eng.run_ibkr_probe(_book))
    eng2 = make_engine(world, tmp_path, monkeypatch)          # same state dir: the restart
    calls2 = _lane(eng2, world)
    calls2["proof"] = "no stop yet"
    run(eng2.recheck_probe_stops())
    assert calls2["verify"] == ["SPYX"] and calls2["freeze"] and any("stop not verified" in t for t in _crit(eng2))
    calls2["proof"] = ""                                       # proven now
    run(eng2.recheck_probe_stops())
    assert eng2.unproven_probes() == []
    run(eng2.recheck_probe_stops())
    assert calls2["verify"] == ["SPYX", "SPYX"]               # proven once: not re-read


def test_a_booking_failure_after_the_socket_pages_freezes_and_never_says_not_sent(world, tmp_path, monkeypatch):
    eng, calls = _setup(world, tmp_path, monkeypatch)

    async def boom(*a, **k):
        raise RuntimeError("journal down (test)")
    monkeypatch.setattr(eng, "_finish", boom)
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.SUBMITTED
    assert any("booking failed" in t for t in _crit(eng)) and not any("not sent" in t for t in _crit(eng))
    assert calls["freeze"] and [it.client_order_id for it in eng.unproven_probes()] == [REF]


def test_an_accepted_probe_after_a_broker_error_is_never_called_protected_without_proof(world, tmp_path,
                                                                                        monkeypatch):
    """Risk (1): never "protected" without the strict proof. Risk 7 (B11, lead ruling): an
    ACCEPTED probe whose later call fails is the probe-unknown family path (the latch, no
    cancel / protect / retry prose); the accepted ledger evidence stays, and the ordinary
    resolve (reads + the strict proof) settles it later."""
    eng, calls = _setup(world, tmp_path, monkeypatch)
    calls["proof"] = "no stop yet"
    real = eng._place_and_wait

    async def lost(req, **kw):
        await real(req, **kw)
        raise BrokerError("server", "poll failed after send (test)", uncertain=True)
    monkeypatch.setattr(eng, "_place_and_wait", lost)
    res = run(eng.run_ibkr_probe(_book))
    assert res.status == IntentStatus.AMBIGUOUS and calls["verify"] == []
    assert eng.ledger.get_intent(res.intent_id).status in (IntentStatus.SUBMITTED, IntentStatus.PARTIALLY_FILLED)
    assert _crit(eng) == ["IBKR stage 1 probe outcome unknown"] and calls["held"]
    assert not any("protected" in b or "recovered" in t for _, t, b in eng.alerts)
    run(eng.resolve_pending())
    assert eng.ledger.get_intent(res.intent_id).status == IntentStatus.FILLED
    assert calls["verify"] == ["SPYX"]
    assert not any("protected" in b for _, _, b in eng.alerts if "recovered" in b)
    assert any("stop not verified" in t for t in _crit(eng)) and eng.unproven_probes()


def test_the_restart_resolve_path_verifies_the_probe_stop(world, tmp_path, monkeypatch):
    """Risk (1): a probe recovered by resolve (restart) is checked by the strict proof too."""
    eng, calls = _setup(world, tmp_path, monkeypatch)
    [iid] = eng.ledger.enqueue_intents([NewIntent(symbol="SPYX", side="buy", dedupe_key=f"ibkr-probe:{REF}",
                                                  client_order_id=REF, origin="ibkr_probe")])
    eng.ledger.claim_intent(iid, check_thesis=False)
    eng.ledger.ack_intent(iid, IntentStatus.AMBIGUOUS, error="crash after send (test)")
    run(eng.broker.submit_order(OrderRequest(symbol="SPYX", side="buy", qty=1, type="limit", time_in_force="day",
                                             limit_price=31.0, client_order_id=REF, position_intent="buy_to_open")))
    calls["proof"] = "no stop yet"
    run(eng.resolve_pending())
    assert eng.ledger.get_intent(iid).status == IntentStatus.FILLED
    assert calls["verify"] == ["SPYX"] and calls["freeze"] and eng.unproven_probes()
