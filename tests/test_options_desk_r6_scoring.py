"""R6 release gate: every desk family shape scores pnl_live_equiv in the ledger.

The manager carries per-leg fills and the leg quotes each order was priced on;
the ledger (slice D, scored by J's model) turns them into a live-equivalent P&L.
A closed multi-leg structure must score non-NULL; a missing or crossed quote
must score NULL, never zero slippage. Synthetic shapes only.
"""

from __future__ import annotations

import asyncio

import pytest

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
    from dataclasses import replace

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


# ---------------------------------------------------------------- cumulative leg fills
def test_cumulative_partial_leg_fills_are_kept_as_increments(world, tmp_path):
    from types import SimpleNamespace

    m, st, s = _open(world, tmp_path, next(c for c in DESK_CASES if c.family == "put_credit_spread"))
    cid = s.open_client_id
    before = {f["contract"]: f["qty"] for f in s.leg_fills if f["cid"] == cid}
    sym = s.legs[0].symbol
    at = world.clock.now()

    def order(qty, px):
        leg = SimpleNamespace(symbol=sym, filled_qty=qty, filled_avg_price=px, side=s.legs[0].side, filled_at=at)
        return SimpleNamespace(client_order_id=cid, legs=[leg], filled_at=at, updated_at=at)

    # a later cumulative reading of the same order (e.g. 3 contracts @ 1.70 avg) replaces the first
    m._note_leg_fills(s, order(abs(before[sym]) + 2, 1.70), "open")
    recs = [f for f in s.leg_fills if f["cid"] == cid and f["contract"] == sym]
    assert len(recs) == 1 and abs(recs[0]["qty"]) == abs(before[sym]) + 2
    m._save()
    rows = st.conn.execute("SELECT qty, price FROM opt_fills WHERE client_order_id=? AND contract=?",
                           (cid, sym)).fetchall()
    total = sum(r[0] for r in rows)
    value = sum(r[0] * r[1] for r in rows)
    assert abs(total) == abs(before[sym]) + 2 and abs(value / total - 1.70) < 1e-6
    m._save()  # idempotent
    assert len(st.conn.execute("SELECT 1 FROM opt_fills WHERE client_order_id=? AND contract=?",
                               (cid, sym)).fetchall()) == len(rows)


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
