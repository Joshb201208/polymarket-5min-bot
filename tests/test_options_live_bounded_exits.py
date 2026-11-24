"""Lead ruling (real money): on a live account no exit goes out as a market order.

Structures that can cost money to close are capped at their maximum value; long
structures walk a short ladder from the last trusted mark down to the minimum tick.
Every use alerts, and an unfilled bounded exit pages the owner. A paper account
keeps today's market fallback (test_options_capped_urgent_close). Synthetic shapes.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from stock_agent.options_book import StructState
from stock_agent.options_exec import close_value_floor
from stock_agent.options_manager import OptionsManager
from stock_agent.options_policy import ExitReason
from tests.test_options_capped_urgent_close import _close_bodies, _opened
from tests.options_support import set_capabilities

IBKR_CAPS = SimpleNamespace(name="ibkr", market_orders_for_options=False)


def run(coro):
    return asyncio.run(coro)


def _alerts(m, severity):
    return [t for sev, t, _ in m.alerts.sent if sev == severity]


@pytest.mark.parametrize(("broker", "bounded"), [
    (SimpleNamespace(is_paper=True), False),
    (SimpleNamespace(is_paper=False), True),
    (SimpleNamespace(), True),  # unknown counts as live
    (SimpleNamespace(is_paper=True, capabilities=IBKR_CAPS), True),  # no option market orders
])
def test_bounded_exits_whenever_the_account_is_live(broker, bounded):
    assert OptionsManager._live_money(SimpleNamespace(broker=broker)) is bounded


def _live(m):
    set_capabilities(m.broker, IBKR_CAPS)


def test_live_urgent_close_of_a_long_structure_ladders_down_never_market(world, tmp_path):
    m, st = _opened(world, tmp_path, "long_straddle")
    _live(m)
    st.close_attempts = 1  # urgent: the paper path would send a market order
    m._wait_or_cancel = _cancel_all(m)  # rung 1 (the mid) rests; rung 2 is under the bid and fills
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    bodies = _close_bodies(world, st)
    assert bodies and all(b["type"] == "limit" for b in bodies), bodies
    credits = [-float(b["limit_price"]) for b in bodies]  # mleg: a closing credit is sent negative
    assert len(credits) >= 2 and credits == sorted(credits, reverse=True) and credits[-1] > 0.01
    assert st.st is StructState.CLOSED, st.notes
    assert any("Options exit bounded" in t for t in _alerts(m, "warning"))
    assert not any("Options exit not filled" in t for t in _alerts(m, "critical"))


def test_live_unfilled_ladder_ends_at_the_minimum_tick_and_pages(world, tmp_path):
    m, st = _opened(world, tmp_path, "long_straddle")
    _live(m)
    st.last_mark_ps, st.last_mark_at = 3.00, world.clock.now().isoformat()
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.0, 0.0)  # no bid anywhere: nothing fills
    st.close_attempts = 1
    m._wait_or_cancel = _cancel_all(m)
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    bodies = _close_bodies(world, st)
    assert len(bodies) == 4 and all(b["type"] == "limit" for b in bodies)
    assert float(bodies[-1]["limit_price"]) == pytest.approx(-0.01)
    assert st.st is not StructState.CLOSED
    assert any("exit not filled" in t for t in _alerts(m, "critical"))
    assert st.close_breach and "bounded (ladder from" in st.close_breach and "market" not in st.close_breach


def test_live_ladder_falls_back_to_the_last_trusted_mark_without_quotes(world, tmp_path):
    m, st = _opened(world, tmp_path, "long_straddle")
    _live(m)
    st.last_mark_ps, st.last_mark_at = 4.20, (world.clock.now() - timedelta(minutes=3)).isoformat()
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.0, 0.0)  # no usable quote now
    st.close_attempts = 1
    m._wait_or_cancel = _cancel_all(m)
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    credits = [-float(b["limit_price"]) for b in _close_bodies(world, st)]
    assert credits == [4.20, 2.80, 1.40, 0.01]
    assert any("last trusted mark" in n for n in st.notes)


def _cancel_all(m):
    async def cancel(order):
        await m.broker.cancel_order(order.id)
        return await m.broker.wait_terminal(order.id, timeout_s=5, poll_s=0.01)
    return cancel


def test_live_deadline_exit_without_a_quote_caps_a_short_structure(world, tmp_path):
    """The no-quote fallback of a non-urgent deadline exit (close_attempts == 0) is capped too."""
    m, st = _opened(world, tmp_path, "put_credit_spread")
    _live(m)
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.0, 0.0)
    run(m._close_v2(st, ExitReason.TIME_EXIT, world.clock.now()))
    bodies = _close_bodies(world, st)
    assert bodies and all(b["type"] == "limit" for b in bodies)
    assert float(bodies[0]["limit_price"]) == pytest.approx(-close_value_floor(st.legs))  # a debit at the width


def test_paper_deadline_exit_without_a_quote_keeps_the_market_fallback(world, tmp_path):
    m, st = _opened(world, tmp_path, "long_straddle")
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.0, 0.0)
    run(m._close_v2(st, ExitReason.TIME_EXIT, world.clock.now()))
    assert _close_bodies(world, st)[0]["type"] == "market"
    assert not any("Options exit bounded" in t for t in _alerts(m, "warning"))
