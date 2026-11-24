"""R10 in-flight deadline after a restart (strategy_analyst's fixture, K).

A persisted R10 put credit spread is reloaded after its earnings cutoff (Thu 3 Dec
2026 16:00 ET on the fake NYSE calendar) with something still working at the
broker: a CLOSING order, or a PENDING open with a fill. Expected:

* a critical cutoff alert straight away, even with the market closed (pre-open);
* exposure and the earnings budget are kept until the broker is flat;
* no second order while the working one is unresolved;
* at the first open session, a retry only after the working order's cancel is
  confirmed;
* a broker-flat book gives no false breach.

Tests marked xfail(strict) describe behaviour the engine doesn't have yet
(options_engineer flips them with the fix). Synthetic shapes only.
"""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from stock_agent.options_book import StructState
from stock_agent.options_manager import _cid
from tests.options_support import make_manager
from tests.test_options_desk_engine import DeskRisk
from tests.test_options_desk_r10 import _hooks, _open

RELEASE = date(2026, 12, 4)  # cutoff: Thu 3 Dec 16:00 ET
_ENGINE_GAP = pytest.mark.xfail(strict=True, reason="R10 in-flight deadline: engine fix pending (options_engineer)")


def run(coro):
    return asyncio.run(coro)


def _restart(world, tmp_path, m):
    m2 = make_manager(world, tmp_path, risk=DeskRisk(), store=m.store, engine_v2=True, desk_enabled=True,
                      families=("put_credit_spread", "long_call"))
    m2._desk = _hooks(RELEASE)
    return m2


def _working_close(world, tmp_path, *, pay: float):
    """An R10 spread whose close order (paying up to `pay`) was sent pre-open on Fri 4 Dec,
    after the Thursday cutoff, and the process then restarted."""
    m, _, out = _open(world, tmp_path, RELEASE)
    assert out.opened, out.reason
    st = m.get(out.opened)
    world.clock.set_et(2026, 12, 4, 8, 0)
    st.close_client_id = _cid("close", st.id, 0)
    order = run(m.broker.submit_raw_order(m._close_body_v2(st, -pay)))
    assert world.alpaca.orders[order.id].is_open  # pre-open: queued for the session
    st.close_order_id, st.state, st.exit_reason = order.id, StructState.CLOSING.value, "event_exit"
    m._save()
    return _restart(world, tmp_path, m), st.id, order.id


def _working_open_with_fill(world, tmp_path):
    """The book still says PENDING (an open order working for one more lot), while the
    broker already holds the first lot's legs."""
    m, _, out = _open(world, tmp_path, RELEASE)
    assert out.opened, out.reason
    st = m.get(out.opened)
    world.clock.set_et(2026, 12, 4, 8, 0)
    cid = _cid("open", st.id, 1)
    body = {"order_class": "mleg", "qty": "1", "time_in_force": "day", "type": "limit", "limit_price": "-4.00",
            "client_order_id": cid, "legs": [{"symbol": lg.symbol, "side": lg.side, "ratio_qty": "1",
                                              "position_intent": "sell_to_open" if lg.side == "sell" else
                                              "buy_to_open"} for lg in st.legs]}
    order = run(m.broker.submit_raw_order(body))  # a 4.00 credit on a 5-wide spread: rests
    assert world.alpaca.orders[order.id].is_open
    st.state, st.open_client_id, st.open_order_id = StructState.PENDING.value, cid, order.id
    m._save()
    return _restart(world, tmp_path, m), st.id, order.id


def _cutoff_alerts(m):
    return [t for sev, t, _ in m.alerts.sent if sev == "critical" and "cutoff" in t.lower()]


def _open_orders(world):
    return [o for o in world.alpaca.orders.values() if o.is_open and not o.parent_id]


def _posts_since(world, n0):
    return [r for r in world.orders_sent()[n0:] if r.method == "POST"]


# ----------------------------------------------------------- pre-open (market closed)
@_ENGINE_GAP
def test_preopen_restart_with_a_working_close_alerts_critical_despite_the_market_gate(world, tmp_path):
    m2, sid, _ = _working_close(world, tmp_path, pay=0.05)
    run(m2.monitor(world.clock.now()))
    assert _cutoff_alerts(m2), m2.alerts.sent


def test_preopen_restart_with_a_working_close_sends_nothing_and_keeps_exposure(world, tmp_path):
    m2, sid, oid = _working_close(world, tmp_path, pay=0.05)
    n0 = len(world.orders_sent())
    run(m2.monitor(world.clock.now()))
    assert _posts_since(world, n0) == []
    assert [o.id for o in _open_orders(world)] == [oid]
    st = m2.get(sid)
    assert st.st.live and sid in {c.structure_id for c in m2.commitments()}
    assert st.earnings_cutoff_at  # the earnings-spanning budget still sees it


# ----------------------------------------------------------- first open session
@_ENGINE_GAP
def test_at_the_open_the_working_close_is_cancelled_before_the_retry(world, tmp_path):
    m2, sid, oid = _working_close(world, tmp_path, pay=0.05)
    world.clock.set_et(2026, 12, 4, 9, 45)
    n0 = len(world.orders_sent())
    run(m2.monitor(world.clock.now()))
    reqs = world.net.requests(service="alpaca")
    cancel_at = next((i for i, r in enumerate(reqs) if r.method == "DELETE" and r.path.endswith(oid)), None)
    assert cancel_at is not None, "the stale working close was never cancelled"
    retry = _posts_since(world, n0)
    assert retry, "no retry at the first open session"
    assert all(reqs.index(r) > cancel_at for r in retry)
    assert world.alpaca.orders[oid].status == "canceled"
    assert len([o for o in _open_orders(world) if o.id != oid]) <= 1


def test_an_unconfirmed_cancel_is_never_followed_by_a_second_order(world, tmp_path):
    m2, sid, oid = _working_close(world, tmp_path, pay=0.05)
    world.alpaca.behaviour.cancel_latency_seconds = 3600  # the cancel stays pending
    world.clock.set_et(2026, 12, 4, 9, 45)
    n0 = len(world.orders_sent())
    run(m2.monitor(world.clock.now()))
    assert _posts_since(world, n0) == []
    assert m2.get(sid).st.live and sid in {c.structure_id for c in m2.commitments()}


def test_broker_flat_after_the_working_close_filled_is_not_a_false_breach(world, tmp_path):
    m2, sid, oid = _working_close(world, tmp_path, pay=5.00)  # pays up to the width: fills at the open
    world.clock.set_et(2026, 12, 4, 9, 45)
    world.clock.advance(1)
    n0 = len(world.orders_sent())
    run(m2.monitor(world.clock.now()))
    assert world.alpaca.orders[oid].status == "filled"
    st = m2.get(sid)
    assert st.st is StructState.CLOSED, st.notes
    assert _posts_since(world, n0) == []
    assert not _cutoff_alerts(m2) and not st.close_breach and m2.exit_deadline_breaches() == {}


# ----------------------------------------------------------- PENDING with a fill
@_ENGINE_GAP
def test_preopen_restart_with_a_pending_open_and_a_fill_alerts_and_keeps_exposure(world, tmp_path):
    m2, sid, oid = _working_open_with_fill(world, tmp_path)
    n0 = len(world.orders_sent())
    run(m2.monitor(world.clock.now()))
    assert _cutoff_alerts(m2), m2.alerts.sent
    assert _posts_since(world, n0) == []
    assert sid in {c.structure_id for c in m2.commitments()}


@_ENGINE_GAP
def test_at_the_open_a_pending_open_past_cutoff_is_cancelled_then_its_legs_closed(world, tmp_path):
    m2, sid, oid = _working_open_with_fill(world, tmp_path)
    world.clock.set_et(2026, 12, 4, 9, 45)
    n0 = len(world.orders_sent())
    run(m2.monitor(world.clock.now()))
    reqs = world.net.requests(service="alpaca")
    cancel_at = next((i for i, r in enumerate(reqs) if r.method == "DELETE" and r.path.endswith(oid)), None)
    assert cancel_at is not None and world.alpaca.orders[oid].status == "canceled"
    closes = [r for r in _posts_since(world, n0) if "close" in str((r.json or {}).get("client_order_id", ""))]
    assert closes and all(reqs.index(r) > cancel_at for r in closes)
