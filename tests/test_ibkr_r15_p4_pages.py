"""Security / lead P4 on 533407f: a broker permId / orderId never reaches a chat page.

Runtime page capture for (a) the Stage 1 probe-filled page, (b) the unconfirmed-cancel
page, (c) the accepted-then-rejected page and (d) the IbkrClient BrokerError texts that
the engine and scheduler page via ``{e}``. The id stays in the root-only journal / log.
Synthetic fixtures only.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError, BrokerOrder
from stock_agent.ibkr.mapping import order_id_of
from tests.exec_helpers import enqueue, make_engine
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, connected, make, own_lot, req, run  # noqa: F401

PERM = 7654321


def _digits_absent(texts, *ids):
    for t in texts:
        for i in ids:
            assert str(i) not in t, (i, t)


# ---------------------------------------------------------------- (a) the probe-filled page

def test_p4a_the_probe_filled_page_carries_no_broker_id():
    from stock_agent.execution import ExecResult
    from stock_agent.ledger import IntentStatus
    from stock_agent.scheduler import StockAgentScheduler as Scheduler

    pages = []

    async def alert(sev, title, body, *, key=None):
        pages.append(f"{title} {body}")

    async def probe_book(symbol, *, max_age_s=60):
        return None

    async def run_ibkr_probe(quote):
        return ExecResult("in-0001", "SPYX", IntentStatus.FILLED, 1.0, 30.0, order_id=str(PERM))
    s = SimpleNamespace(broker=SimpleNamespace(prepare_probe=lambda **kw: None),
                        prices=SimpleNamespace(probe_book=probe_book), _alert=alert,
                        engine=SimpleNamespace(run_ibkr_probe=run_ibkr_probe), _session_broker=lambda: True,
                        _entries_enabled=lambda: True, _broker_protection_key=None)
    run(Scheduler._maybe_send_probe(s))
    assert pages and "probe filled" in pages[0]
    _digits_absent(pages, PERM)


# ---------------------------------------------------------------- (b)/(c) engine pages

def test_p4b_the_unconfirmed_cancel_page_names_the_ref_not_the_broker_id(world, tmp_path, monkeypatch):
    from tests.test_execution import _stops

    a = world.alpaca
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    a.seed_position("AAA", 10, 45.0)
    eng = make_engine(world, tmp_path, monkeypatch)
    run(eng.ledger.refresh("t"))
    run(eng.ensure_protection())
    stop = _stops(a, "AAA")[0]

    async def unproven(order_id, *, timeout_s, poll_s=2.0):
        o = await eng.broker.get_order(order_id)
        return o.model_copy(update={"status": "pending_proof"})
    monkeypatch.setattr(eng.broker, "wait_terminal", unproven)
    try:
        run(eng.execute_intent(enqueue(eng, "AAA", "sell", rule="model")))
    except Exception:  # noqa: BLE001 - the exit reports the unproven cancel
        pass
    bodies = [f"{t} {b}" for s, t, b in eng.alerts if "cancel not confirmed" in t]
    assert bodies, eng.alerts
    _digits_absent(bodies, stop.id)


def test_p4c_the_rejected_page_names_the_ref_not_the_broker_id(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    orig = eng.broker.wait_terminal
    seen = []

    async def rejecting(order_id, **kw):
        o = await eng.broker.get_order(order_id)
        if o.side == "buy" and o.type != "stop":
            seen.append(order_id)
            await eng.broker.cancel_order(order_id)
            return BrokerOrder.model_validate({**o.model_dump(), "status": "rejected", "filled_qty": 0})
        return await orig(order_id, **kw)
    monkeypatch.setattr(eng.broker, "wait_terminal", rejecting)
    run(eng.execute_intent(enqueue(eng, "AAA", "buy", ref=50)))
    bodies = [f"{t} {b}" for s, t, b in eng.alerts if "rejected by the broker" in t]
    assert bodies and seen
    _digits_absent(bodies, *seen)


# ---------------------------------------------------------------- (d) IbkrClient error texts

def test_p4d_client_error_texts_carry_no_broker_id():
    async def go():
        ib, c = make()
        ib.next_perm = PERM
        own_lot(c, ib, 1)
        await connected(c)
        texts = []
        o = await c.submit_order(req(side="sell", type="stop", stop_price=30.0, limit_price=None,
                                     time_in_force="gtc", position_intent="sell_to_close"))
        assert o.id == str(PERM)
        ib.modify_error = 10148
        with pytest.raises(BrokerError) as e:
            await c.replace_order(o.id, stop_price=31.0)
        texts.append(str(e.value))
        ib.modify_error = 0
        ib._trades[0].orderStatus.status = "PreSubmitted"
        await c.cancel_order(o.id)
        assert (await c.wait_terminal(o.id, timeout_s=0.1, poll_s=0.01)).status == "canceled"
        with pytest.raises(BrokerError) as e:
            await c.replace_order(o.id, stop_price=31.0)                   # already terminal
        texts.append(str(e.value))
        for bad in ("8888888", "pending:17:9999999"):
            with pytest.raises(BrokerError) as e:
                await c.get_order(bad)
            texts.append(str(e.value))
            with pytest.raises(BrokerError) as e:
                await c.cancel_order(bad)
            texts.append(str(e.value))
        t = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, client_id=7, order_id=6543210)
        fid = order_id_of(t.order, t.orderStatus)
        with pytest.raises(BrokerError) as e:
            await c.cancel_order(fid)
        texts.append(str(e.value))
        assert "not the bot's" in texts[-1]
        _digits_absent(texts, PERM, 8888888, 9999999, 6543210, fid)
        await c.aclose()
    run(go())
