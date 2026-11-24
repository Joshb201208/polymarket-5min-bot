"""R6 release gate: every desk family shape scores pnl_live_equiv in the ledger.

The manager carries per-leg fills and the leg quotes each order was priced on;
the ledger (slice D, scored by J's model) turns them into a live-equivalent P&L.
A closed multi-leg structure must score non-NULL; a missing or crossed quote
must score NULL, never zero slippage. Synthetic shapes only.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.options_book import StructState
from stock_agent.options_ledger_book import boot_options_ledger, build_options_store
from stock_agent.options_policy import ExitReason
from stock_agent.state_store import StateStore
from tests.options_desk_shapes import DESK_CASES
from tests.options_support import make_manager
from tests.test_options_desk_engine import DeskRisk


class _Risk(DeskRisk):
    """B stand-in whose certified max loss is always positive (debit families too)."""

    def evaluate_trade(self, snapshot, intent, *, now=None, controls=None):
        from decimal import Decimal as D

        from stock_agent.options_desk_risk import OptionOrderRisk
        from stock_agent.risk_manager import RiskVerdict

        self.intents.append(intent)
        self.controls.append(controls)
        ml = D(str(intent.option_max_loss)) + D(5)
        return RiskVerdict(True, (), option_order_risk=OptionOrderRisk(ml, D(5), ml, ml, D(0), D(9500)))
from tests.test_options_desk_engine_gates import evaluate, hooks_for, seed

ON = {"OPTIONS_DESK_LEDGER": "true"}
IDS = [c.family for c in DESK_CASES]


def run(coro):
    return asyncio.run(coro)


def _desk(world, tmp_path, case):
    from types import SimpleNamespace

    st = StateStore(tmp_path / "state.sqlite3", clock=world.clock.now)
    book, ledger = build_options_store(st, None, ON, clock=world.clock.now)
    st.open()
    boot_options_ledger(ledger)
    m = make_manager(world, tmp_path, risk=_Risk(), store=book, universe=(case.underlying,), engine_v2=True,
                     desk_enabled=True, families=(case.family,))
    m._desk = hooks_for(case)
    if case.shares:
        lot = SimpleNamespace(qty=case.shares, qty_available=case.shares, meta=SimpleNamespace(position_id="lot-1"))
        m._snapshot = lambda: SimpleNamespace(holding=lambda s: lot if s == case.underlying else None)
    return m, st


def _score(st, sid):
    row = st.conn.execute("SELECT state, pnl_live_equiv_usd, live_equiv_reason FROM opt_structures"
                          " WHERE structure_id=?", (sid,)).fetchone()
    return tuple(row)


def _open(world, tmp_path, case):
    seed(world, case)
    m, st = _desk(world, tmp_path, case)
    out = evaluate(m, case, world)
    assert out.opened, out.reason
    return m, st, m.get(out.opened)


def _close(m, world, s):
    s.close_attempts = 1  # urgent: market close, so a bad quote cannot stop the exit itself
    run(m._close_v2(s, ExitReason.TIME_EXIT, world.clock.now()))
    assert s.st is StructState.CLOSED, s.notes


@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_closed_structure_scores_live_equivalent(world, tmp_path, case):
    m, st, s = _open(world, tmp_path, case)
    assert {f["contract"] for f in s.leg_fills} == {lg.symbol for lg in s.legs}
    assert set(s.order_quotes[s.open_client_id]) == {lg.symbol for lg in s.legs}
    _close(m, world, s)
    state, pnl, reason = _score(st, s.id)
    assert state == "closed" and pnl is not None, reason


@pytest.mark.parametrize("bad", ["missing", "crossed"])
@pytest.mark.parametrize("case", [c for c in DESK_CASES if c.family in ("put_credit_spread", "iron_condor",
                                                                         "long_straddle")],
                         ids=["put_credit_spread", "iron_condor", "long_straddle"])
def test_missing_or_crossed_quote_scores_null(world, tmp_path, case, bad):
    m, st, s = _open(world, tmp_path, case)
    leg = s.legs[0].symbol
    q = dict(s.order_quotes[s.open_client_id])
    if bad == "missing":
        q.pop(leg)
    else:
        bid, ask, at = q[leg]
        q[leg] = [ask + 0.50, ask, at]  # bid above ask
    # replace the open evidence before the ledger has ever recorded quotes for this order
    st.conn.execute("UPDATE opt_orders SET leg_quotes_json='{}' WHERE client_order_id=?", (s.open_client_id,))
    s.order_quotes[s.open_client_id] = q
    m._save()
    _close(m, world, s)
    state, pnl, reason = _score(st, s.id)
    assert state == "closed" and pnl is None and reason, (pnl, reason)



# ---------------------------------------------------------------- per-order grade
def test_close_scores_on_its_own_quote_grade_not_the_entry_grade(world, tmp_path):
    
    case = next(c for c in DESK_CASES if c.family == "put_credit_spread")
    seed(world, case)
    m, st = _desk(world, tmp_path, case)
    m._desk = replace(m._desk, option_feed_grade="realtime")
    out = evaluate(m, case, world)
    assert out.opened, out.reason
    s = m.get(out.opened)
    assert s.order_grades[s.open_client_id] == "realtime"
    m._desk = replace(m._desk, option_feed_grade="indicative")
    _close(m, world, s)
    assert s.order_grades[s.close_client_id] == "indicative"
    grades = dict(st.conn.execute("SELECT purpose, quote_grade FROM opt_orders WHERE structure_id=? AND"
                                  " filled_qty > 0", (s.id,)).fetchall())
    assert grades == {"open": "realtime", "close": "indicative"}


# ---------------------------------------------------------------- fill provenance (lead R6 ruling)
# FILL activity shape: https://docs.alpaca.markets/us/docs/account-activities (id, order_id, symbol,
# side, price, qty per execution, transaction_time); order_id filter:
# https://docs.alpaca.markets/us/changelog/2026-07-29-order-id-filter-9c4bad7
STRADDLE = next(c for c in DESK_CASES if c.family == "long_straddle")


def _sources(st, sid):
    return sorted({r[0] for r in st.conn.execute("SELECT source FROM opt_fills WHERE structure_id=?", (sid,))})


SINGLE = next(c for c in DESK_CASES if c.family == "index_put_hedge")  # one-leg desk family


def test_ordinary_full_fill_is_proved_by_venue_fills_and_scores(world, tmp_path):
    m, st, s = _open(world, tmp_path, next(c for c in DESK_CASES if c.family == "iron_condor"))
    opens = [f for f in s.leg_fills if f["purpose"] == "open"]
    assert {f["proof"] for f in opens} == {"activity"} and all(f["at"] for f in opens)
    _close(m, world, s)
    assert _sources(st, s.id) == ["book_activity"]
    state, pnl, reason = _score(st, s.id)
    assert pnl is not None, reason


def _two_lot(world, tmp_path, monkeypatch, case=STRADDLE, *, requote=None):
    """A two-lot open the fake fills one unit per minute. The poller only ever hands the
    terminal order to the engine, so the partial is never surfaced to the fill recorder;
    the venue FILL activities are the only record of the two executions."""
    syms = seed(world, case)
    m, st = _desk(world, tmp_path, case)
    monkeypatch.setattr(m, "_lots", lambda *a, **k: 2)
    for _ in range(6):  # every rung of the entry ladder fills one unit per minute
        world.alpaca.script_mleg_partial_units([1, 1])
        for sym in syms:
            world.alpaca.script_partial_fills(sym, [1, 1])
    if requote:
        real = m.broker.get_order
        state = {"n": 0}

        async def get_order(oid):
            o = await real(oid)
            state["n"] += 1
            if state["n"] == 1:
                requote()  # the market moves between the two executions
            return o

        monkeypatch.setattr(m.broker, "get_order", get_order)
    out = evaluate(m, case, world)
    world.alpaca.mleg_unit_scripts.clear()
    world.alpaca.fill_scripts.clear()
    if requote:
        monkeypatch.setattr(m.broker, "get_order", real)
    assert out.opened, out.reason
    return m, st, m.get(out.opened)


def test_unsurfaced_partial_is_scored_per_venue_execution(world, tmp_path, monkeypatch):
    m, st, s = _two_lot(world, tmp_path, monkeypatch)
    opens = [f for f in s.leg_fills if f["purpose"] == "open"]
    assert s.qty == 2 and {f["proof"] for f in opens} == {"activity"}, opens
    for lg in s.legs:
        mine = sorted((f for f in opens if f["contract"] == lg.symbol), key=lambda f: f["at"])
        assert len(mine) == 2 and sum(abs(f["qty"]) for f in mine) == 2  # one slice per execution
        assert mine[0]["at"] < mine[1]["at"] and mine[0]["slice_id"] != mine[1]["slice_id"]
    _close(m, world, s)
    assert _sources(st, s.id) == ["book_activity"]
    state, pnl, reason = _score(st, s.id)
    assert state == "closed" and pnl is not None, reason


def test_hedge_order_with_two_unsurfaced_executions_scores_each_execution(world, tmp_path, monkeypatch):
    """K's reproduction on the real path: one two-lot order executes a unit, the market
    moves, the second unit executes a minute later. The engine only ever handled the
    terminal order; the venue FILLs are the slices and each is stored and scored as its
    own execution (the -102.60 arithmetic is pinned in test_options_ledger_slices)."""
    def requote():
        for sym, q in list(world.alpaca.quotes.items()):
            if len(sym) > 10 and q.ask and q.ask > 0.5:
                world.alpaca.set_option_quote(sym, round(q.bid - 0.40, 2), round(q.ask - 0.40, 2))

    m, st, s = _two_lot(world, tmp_path, monkeypatch, SINGLE, requote=requote)
    for lg in s.legs:
        mine = sorted((f for f in s.leg_fills if f["purpose"] == "open" and f["contract"] == lg.symbol),
                      key=lambda f: f["at"])
        assert [f["proof"] for f in mine] == ["activity", "activity"], mine
        assert [abs(f["qty"]) for f in mine] == [1, 1]
        assert mine[0]["at"] < mine[1]["at"] and mine[0]["slice_id"] != mine[1]["slice_id"]
    _close(m, world, s)
    state, pnl, reason = _score(st, s.id)
    assert state == "closed" and pnl is not None, reason
    rows = st.conn.execute("SELECT contract, qty, price, source FROM opt_fills WHERE structure_id=? AND"
                           " client_order_id=? ORDER BY contract, at", (s.id, s.open_client_id)).fetchall()
    want = sorted((f["contract"], f["qty"], f["price"], "book_activity") for f in s.leg_fills
                  if f["purpose"] == "open")
    assert sorted(tuple(r) for r in rows) == want and len(rows) == 4


def test_activities_unavailable_fall_back_to_the_order_record(world, tmp_path, monkeypatch):
    async def down(*a, **k):
        raise BrokerError("network", "activities unavailable")

    seed(world, STRADDLE)
    m, st = _desk(world, tmp_path, STRADDLE)
    monkeypatch.setattr(m.broker, "get_activities", down)
    out = evaluate(m, STRADDLE, world)
    s = m.get(out.opened)
    opens = [f for f in s.leg_fills if f["purpose"] == "open"]
    assert {f["proof"] for f in opens} == {"order_record"} and all(f["at"] for f in opens)
    _close(m, world, s)
    assert _sources(st, s.id) == ["book_order_complete"]  # D's order_record bucket
    state, pnl, reason = _score(st, s.id)
    assert pnl is not None, reason  # scorable for CUT/PAUSE; never counts toward PROMOTE


def test_activities_that_do_not_reconcile_keep_the_order_record(world, tmp_path, monkeypatch):
    seed(world, STRADDLE)
    m, st = _desk(world, tmp_path, STRADDLE)
    real = m.broker.get_activities

    async def short(*a, **k):
        return [dict(a, qty="0.5") for a in await real(*a, **k)]  # quantities that do not sum

    monkeypatch.setattr(m.broker, "get_activities", short)
    s = m.get(evaluate(m, STRADDLE, world).opened)
    assert {f["proof"] for f in s.leg_fills if f["purpose"] == "open"} == {"order_record"}


def test_report_time_retry_upgrades_the_fallback_idempotently(world, tmp_path, monkeypatch):
    seed(world, STRADDLE)
    m, st = _desk(world, tmp_path, STRADDLE)
    real = m.broker.get_activities

    async def down(*a, **k):
        raise BrokerError("network", "activities unavailable")

    monkeypatch.setattr(m.broker, "get_activities", down)
    s = m.get(evaluate(m, STRADDLE, world).opened)
    raw = {f["contract"]: f["at"] for f in s.leg_fills}
    monkeypatch.setattr(m.broker, "get_activities", real)
    assert run(m.retry_fill_proofs()) == 1
    assert {f["proof"] for f in s.leg_fills} == {"activity"}
    assert {f["contract"]: f["at"] for f in s.leg_fills} == raw  # the broker's own execution times
    before = list(s.leg_fills)
    assert run(m.retry_fill_proofs()) == 0 and s.leg_fills == before


def _synthetic_complete(s, cid, times):
    legs = [SimpleNamespace(id=f"leg{i}", symbol=lg.symbol, side=lg.side, filled_qty=1.0, filled_avg_price=1.0,
                            filled_at=t) for i, (lg, t) in enumerate(zip(s.legs, times))]
    return SimpleNamespace(id="o-syn", client_order_id=cid, status="filled", legs=legs,
                           filled_at=None, updated_at=times[-1] if times[-1] else None)


def test_missing_broker_time_is_unproved_never_the_processing_clock(world, tmp_path):
    m, st, s = _open(world, tmp_path, next(c for c in DESK_CASES if c.family == "put_credit_spread"))
    s.leg_fills = [f for f in s.leg_fills if f["purpose"] != "open"]
    m._note_leg_fills(s, _synthetic_complete(s, s.open_client_id, [None, None]), "open")
    recs = [f for f in s.leg_fills if f["purpose"] == "open"]
    assert recs and all(f["proof"] == "unproved" and f["at"] is None for f in recs)


def test_legs_filled_sixty_seconds_apart_score_null(world, tmp_path):
    """K's T0 / T0+60s case: legs of one package pair only within 2 s (D's _order_slices)."""
    from datetime import timedelta

    m, st, s = _open(world, tmp_path, next(c for c in DESK_CASES if c.family == "put_credit_spread"))
    t0 = datetime.fromisoformat(s.leg_fills[0]["at"])
    s.leg_fills = [f for f in s.leg_fills if f["purpose"] != "open"]
    m._note_leg_fills(s, _synthetic_complete(s, s.open_client_id, [t0, t0 + timedelta(seconds=60)]), "open")
    _close(m, world, s)
    state, pnl, reason = _score(st, s.id)
    assert pnl is None and reason


# ---------------------------------------------------------------- NULL, never zero slippage
def test_legacy_multileg_without_leg_evidence_scores_null_with_reason(world, tmp_path):
    m, st, s = _open(world, tmp_path, next(c for c in DESK_CASES if c.family == "iron_condor"))
    s.leg_fills.clear()  # what a legacy-path structure carries: no per-leg evidence
    st.conn.execute("DELETE FROM opt_fills WHERE structure_id=?", (s.id,))
    _close(m, world, s)
    s.leg_fills = [f for f in s.leg_fills if f["purpose"] != "close"]
    m._save()
    state, pnl, reason = _score(st, s.id)
    assert state == "closed" and pnl is None and reason


def test_partial_close_without_full_evidence_scores_null_with_reason(world, tmp_path, monkeypatch):
    m, st, s = _open(world, tmp_path, next(c for c in DESK_CASES if c.family == "put_credit_spread"))
    real = m._note_leg_fills
    keep = s.legs[0].symbol

    def one_sided(st_, order, purpose):  # only one leg's close fill is readable (partial / one-sided)
        real(st_, order, purpose)
        if purpose == "close":
            st_.leg_fills = [f for f in st_.leg_fills if f["purpose"] != "close" or f["contract"] == keep]

    monkeypatch.setattr(m, "_note_leg_fills", one_sided)
    _close(m, world, s)
    state, pnl, reason = _score(st, s.id)
    assert state == "closed" and pnl is None and reason, (pnl, reason)
