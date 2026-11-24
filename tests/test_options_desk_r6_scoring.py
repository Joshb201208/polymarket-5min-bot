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

