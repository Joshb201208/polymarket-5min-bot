"""Slice A lifecycle fixes: certified max loss, event exits, linked lot, preview inputs.

Synthetic shapes only; reuses the desk engine fixture.
"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from stock_agent.margin_capacity import MarginCapacity, MarginRegime
from stock_agent.options_book import Leg, Structure
from stock_agent.options_families import Family
from stock_agent.options_policy import ExitReason
from stock_agent.options_select import Selection
from tests.test_options_desk_engine import desk_manager, idea, run

ET = ZoneInfo("America/New_York")


def test_certified_max_loss_survives_fill_and_persistence(world, tmp_path):
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert out.opened, out.reason
    st = m.get(out.opened)
    intent = risk.intents[0]
    certified = float(500 - abs(intent.option_worst_net_premium) + 5)  # the stub's OptionOrderRisk.max_loss
    assert st.certified_max_loss == pytest.approx(certified)
    assert st.max_loss != pytest.approx(certified)  # live payoff max loss moved after the fill ...
    m._v2_after_fill(st)
    assert st.certified_max_loss == pytest.approx(certified)  # ... the certified figure never does
    back = Structure.from_dict(asdict(st))
    assert back.certified_max_loss == pytest.approx(certified)


def _st(family: str, event_at: datetime | None) -> Structure:
    exp = "2026-12-18"
    legs = [Leg("AAA261218C00100000", "buy", "call", 100.0, exp), Leg("AAA261218P00100000", "buy", "put", 100.0, exp)]
    g = {"event_at": event_at.isoformat()} if event_at else {}
    return Structure("s1", "AAA", family, None, 1, exp, legs, family=family, entry_greeks=g)


def _hooks(m, known, nxt):
    m._desk = replace(m._desk, earnings=lambda s: (known, nxt))


def test_ibkr_only_same_day_profit_targets_reserve_pdt_and_never_delay_risk_exit(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    m._config = SimpleNamespace(BROKER="ibkr")
    now = world.clock.now()
    st = _st("put_credit_spread", None)
    st.opened_at = now.isoformat()
    cap = MarginCapacity(now, "USD", MarginRegime.REG_T, Decimal(10000), day_trades_remaining=1, ready=True)
    result = ExitReason.PROFIT_TARGET
    reads = 0

    async def exit_due(_st, _now):
        return result

    async def snapshot():
        nonlocal reads
        reads += 1
        return SimpleNamespace(margin_capacity=cap)

    m._exit_due = m._exit_due_v2 = exit_due
    m._snapshot = snapshot
    assert run(m._managed_exit_reason(st, now, v2=True)) is None and reads == 1
    result = ExitReason.LOSS_LIMIT
    assert run(m._managed_exit_reason(st, now, v2=True)) is result and reads == 1
    result = ExitReason.PROFIT_TARGET
    st.opened_at = (now - timedelta(days=1)).isoformat()
    assert run(m._managed_exit_reason(st, now, v2=True)) is result and reads == 1
    st.opened_at = now.isoformat()
    cap = replace(cap, day_trades_remaining=-1)
    assert run(m._managed_exit_reason(st, now, v2=False)) is result and reads == 2
    cap = replace(cap, at=now - timedelta(minutes=4))
    assert run(m._managed_exit_reason(st, now, v2=False)) is None and reads == 3
    m._config = SimpleNamespace(BROKER="alpaca")
    assert run(m._managed_exit_reason(st, now, v2=True)) is result and reads == 3


def test_ibkr_xsp_seven_calendar_day_deadline_preempts_quotes_and_profit_brake(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    m._config = SimpleNamespace(BROKER="ibkr")
    st = _st("put_credit_spread", None)
    st.underlying = "XSP"
    expiry = st.expiry_date
    now = datetime.combine(expiry - timedelta(days=7), datetime.min.time(), ET)

    async def normal_exit(_st, _now):
        return ExitReason.LOSS_LIMIT

    m._exit_due_v2 = normal_exit
    assert run(m._managed_exit_reason(st, now - timedelta(days=1), v2=True)) is ExitReason.LOSS_LIMIT
    assert run(m._managed_exit_reason(st, now, v2=True)) is ExitReason.DTE_EXIT
    m._config = SimpleNamespace(BROKER="alpaca")
    assert run(m._managed_exit_reason(st, now, v2=True)) is ExitReason.LOSS_LIMIT


def test_event_long_vol_exits_from_the_first_session_after_release(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    now = world.clock.now()
    after_close = datetime(2026, 11, 24, 16, 5, tzinfo=ET)  # Tue after the close -> Wed trades it
    st = _st("long_straddle", after_close)
    _hooks(m, True, date(2026, 11, 24))
    assert run(m._event_state(st, Family.LONG_STRADDLE, now, date(2026, 11, 24))) == (False, False)
    assert run(m._event_state(st, Family.LONG_STRADDLE, now, date(2026, 11, 25)))[0] is True
    premarket = datetime(2026, 11, 24, 7, 0, tzinfo=ET)  # Tue before the open -> Tue trades it
    assert run(m._event_state(_st("long_straddle", premarket), Family.LONG_STRADDLE, now, date(2026, 11, 24)))[0]
    # rescheduled event: exit at the next permitted close
    _hooks(m, True, date(2026, 12, 3))
    assert run(m._event_state(st, Family.LONG_STRADDLE, now, date(2026, 11, 23))) == (False, True)


def test_short_vol_exits_before_a_newly_confirmed_event(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    now = world.clock.now()
    st = _st("put_credit_spread", None)
    today = date(2026, 11, 23)
    nxt = m._next_session_date(today)
    _hooks(m, True, nxt)
    assert run(m._event_state(st, Family.PUT_CREDIT_SPREAD, now, today)) == (None, True)
    _hooks(m, True, today + timedelta(days=21))
    assert run(m._event_state(st, Family.PUT_CREDIT_SPREAD, now, today)) == (None, False)
    _hooks(m, False, None)
    assert run(m._event_state(st, Family.PUT_CREDIT_SPREAD, now, today)) == (None, False)


def _snap(qty, avail, position_id):
    h = SimpleNamespace(qty=qty, qty_available=avail, meta=SimpleNamespace(position_id=position_id))
    return SimpleNamespace(holding=lambda sym: h)


def test_protection_follows_the_original_lot_only(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    assert m._lot_shares(_snap(200, 200, "lot-1"), "AAA", "lot-1") == 200
    # the original lot was sold and a different same-symbol lot bought: no coverage
    assert m._lot_shares(_snap(200, 200, "lot-2"), "AAA", "lot-1") == 0
    assert m._lot_shares(_snap(200, 200, "lot-1"), "AAA", None) == 0
    # zero available is zero, not silently the total
    assert m._held_shares(_snap(200, 0, "lot-1"), "AAA") == 0
    assert m._held_shares(_snap(200, None, "lot-1"), "AAA") == 200


def test_preview_with_idea_uses_the_open_path_inputs(world, tmp_path):
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    before = len(world.orders_sent())
    out = run(m.preview("AAA", "put_credit_spread", "bullish", idea=idea(now)))
    assert isinstance(out, Selection), out
    kw = run(m._selection_inputs(idea(now), Family.PUT_CREDIT_SPREAD, "AAA", None))
    assert kw == {}  # no condor universe hook, no long-vol or lot inputs for this family
    ev = idea(now, meta={
        "event_move": "0.08", "event_move_asof": (now - timedelta(days=1)).isoformat(),
        "event_implied_asof": (now - timedelta(minutes=1)).isoformat(),
        "event_move_expires_at": (now + timedelta(minutes=1)).isoformat(),
    })
    from dataclasses import replace
    ev = replace(ev, proof=replace(ev.proof, kind=__import__("stock_agent.options_ideas", fromlist=["ProofKind"]).ProofKind.EVENT_VOL,
                                   event_at=now + timedelta(days=2)))
    kw = run(m._selection_inputs(ev, Family.LONG_STRADDLE, "AAA", None))
    assert kw["track"] == "event" and kw["event_move"] == pytest.approx(0.08) and kw["event_date"] == ev.proof.event_at.date()
    assert len(world.orders_sent()) == before and not risk.intents


def test_protective_put_lot_link_survives_restart_and_reconcile(world, tmp_path):
    """K: the equity link (role protects, position_id, shares) must survive a restart and
    a broker reconcile; coverage is judged against that original lot only."""
    import asyncio
    from types import SimpleNamespace

    from tests.options_desk_shapes import DESK_CASES
    from tests.test_options_desk_engine_gates import evaluate, manager, seed

    case = next(c for c in DESK_CASES if c.family == "protective_put")
    seed(world, case)
    m, _ = manager(world, tmp_path, case)
    out = evaluate(m, case, world)
    assert out.opened, out.reason
    link = dict(m.get(out.opened).equity_link)
    assert link["role"] == "protects" and link["position_id"] == "lot-1" and link["shares"] == 100

    m2, _ = manager(world, tmp_path, case)  # restart on the same book
    asyncio.run(m2.reconcile(world.clock.now()))
    st = m2.get(out.opened)
    assert st is not None and st.equity_link == link
    now = world.clock.now()
    assert asyncio.run(m2._exit_due_v2(st, now)) is None  # same lot: still covered

    other = SimpleNamespace(qty=100, qty_available=100, meta=SimpleNamespace(position_id="lot-2"))
    m2._snapshot = lambda: SimpleNamespace(holding=lambda s: other if s == case.underlying else None)
    assert asyncio.run(m2._exit_due_v2(st, now)) is not None  # a different lot never inherits the hedge
