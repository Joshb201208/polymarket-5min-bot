"""First-trade probe for the mleg credit sign (lead ruling on 8e9cdee).

Alpaca's mleg credit sign is verified from the docs but not yet live. The first
credit multi-leg open is one lot; a broker rejection of it, or a fill on the
wrong side of zero (paid instead of received), latches a persisted pause on
credit families and alerts the owner. Synthetic shapes only.
"""

from __future__ import annotations

from types import SimpleNamespace
import asyncio

from stock_agent.broker import BrokerError, BrokerOrder
from tests.options_desk_shapes import DESK_CASES
from tests.test_options_desk_engine_gates import evaluate, seed
from tests.test_options_desk_engine_gates import manager as _manager
from tests.options_support import set_capabilities


PCS = next(c for c in DESK_CASES if c.family == "put_credit_spread")
STRADDLE = next(c for c in DESK_CASES if c.family == "long_straddle")


def manager(world, tmp_path, case):
    return _manager(world, tmp_path, case)[0]


def run(coro):
    return asyncio.run(coro)


def _probe(m):
    return m._credit_probe_record().get("state", "pending")


def _critical(m):
    return [t for sev, t, _ in m.alerts.sent if sev == "critical"]


def test_first_credit_open_is_one_lot_and_verifies_the_sign(world, tmp_path):
    seed(world, PCS)
    m = manager(world, tmp_path, PCS)
    assert m._credit_probe_state("put_credit_spread") == "pending"
    out = evaluate(m, PCS, world)
    assert out.opened, out.reason
    st = m.get(out.opened)
    assert st.qty == 1
    assert _probe(m) == "verified" and m._credit_probe_record()["net"] < 0


def test_probe_does_not_apply_to_debit_or_single_leg_families(world, tmp_path):
    m = manager(world, tmp_path, PCS)
    assert m._credit_probe_state("long_straddle") is None
    assert m._credit_probe_state("covered_call") is None
    assert m._credit_probe_state("iron_condor") == "pending"


def test_broker_rejection_of_the_probe_latches_and_alerts(world, tmp_path):
    seed(world, PCS)
    m = manager(world, tmp_path, PCS)
    world.alpaca.reject_next_mleg("order rejected: invalid net price for credit spread", 422)
    out = evaluate(m, PCS, world)
    assert not out.opened
    assert _probe(m) == "latched"
    assert "Options credit families paused" in _critical(m)
    again = evaluate(m, PCS, world, idea_id="i2")
    assert not again.opened and "credit families paused" in again.reason


def test_benign_rejection_does_not_latch(world, tmp_path):
    seed(world, PCS)
    m = manager(world, tmp_path, PCS)
    world.alpaca.reject_next_mleg("insufficient options buying power", 403)
    evaluate(m, PCS, world)
    assert _probe(m) == "pending"


def _order(st, prices):
    legs = [BrokerOrder(id=f"l{i}", symbol=lg.symbol, side=lg.side, status="filled", filled_qty=1.0,
                        filled_avg_price=px, ratio_qty=1.0)
            for i, (lg, px) in enumerate(zip(st.legs, prices))]
    return BrokerOrder(id="o1", client_order_id=st.open_client_id or "c", status="filled", order_class="mleg",
                       filled_qty=1.0, legs=legs)


def _pcs_structure(world, tmp_path):
    seed(world, PCS)
    m = manager(world, tmp_path, PCS)
    out = evaluate(m, PCS, world)
    st = m.get(out.opened)
    m.meta.pop("credit_probe")  # back to pending, as if this were the first credit fill
    return m, st


def test_fill_on_the_wrong_side_of_zero_latches_and_alerts(world, tmp_path):
    m, st = _pcs_structure(world, tmp_path)
    short_first = [0.50 if lg.side == "sell" else 0.80 for lg in st.legs]  # paid 0.30 for a credit spread
    run(m._credit_probe_on_fill(st, _order(st, short_first)))
    assert _probe(m) == "latched" and "paid" in m._credit_probe_record()["reason"]
    assert "Options credit families paused" in _critical(m)


def test_missing_leg_price_is_unverified_not_a_pass(world, tmp_path):
    m, st = _pcs_structure(world, tmp_path)
    run(m._credit_probe_on_fill(st, _order(st, [None, None])))
    assert _probe(m) == "pending"
    assert any(t == "Options credit probe unverified" for _, t, _ in m.alerts.sent)


def test_latch_survives_restart_and_only_the_owner_clears_it(world, tmp_path):
    m, st = _pcs_structure(world, tmp_path)
    run(m._credit_probe_latch(st, "test latch"))
    m2 = manager(world, tmp_path, PCS)
    m2._ensure_loaded()
    assert m2._credit_probe_state("put_credit_spread") == "latched"
    m2.clear_credit_probe_latch(by="owner")
    assert m2._credit_probe_state("put_credit_spread") == "pending"


def test_latch_leaves_debit_families_open(world, tmp_path):
    seed(world, STRADDLE)
    m = manager(world, tmp_path, STRADDLE)
    m._ensure_loaded()
    m.meta["credit_probe"] = {"state": "latched", "reason": "test"}
    out = evaluate(m, STRADDLE, world)
    assert out.opened, out.reason


def test_rejection_error_object_kind(world, tmp_path):
    m, st = _pcs_structure(world, tmp_path)
    run(m._credit_probe_on_reject(st, BrokerError("rejected", "order rejected", status=422)))
    assert _probe(m) == "latched"


def test_event_exit_without_a_usable_quote_closes_at_market(world, tmp_path):
    from stock_agent.options_book import StructState
    from stock_agent.options_policy import ExitReason

    seed(world, STRADDLE)
    m = manager(world, tmp_path, STRADDLE)
    out = evaluate(m, STRADDLE, world)
    st = m.get(out.opened)
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.0, 0.0)  # no usable two-sided quote
    status = run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    assert status != "no usable quote"
    assert "no usable quote for a deadline exit; closing at market" in st.notes[-3:] or st.st is StructState.CLOSED
    assert not any("close skipped" in n for n in st.notes)


def test_vol_hook_failure_is_journaled_with_its_error_class(world, tmp_path):
    from dataclasses import replace

    seed(world, PCS)
    m = manager(world, tmp_path, PCS)

    def broken(sym, quotes, now):
        raise TypeError("get_chain_strikes() got an unexpected keyword argument 'dte_range'")

    m._desk = replace(m._desk, vol=broken)
    out = evaluate(m, PCS, world)
    assert not out.opened
    ev = [f for k, f in m.journal.events if k == "options.desk_vol_unavailable"]
    assert ev and ev[0] == {"underlying": PCS.underlying, "error_class": "TypeError"}


def test_probe_state_is_keyed_per_broker(world, tmp_path):
    """INTERFACES §7: Alpaca's verified sign never carries to IBKR, which re-probes on BAG."""
    seed(world, PCS)
    m = manager(world, tmp_path, PCS)
    out = evaluate(m, PCS, world)
    assert out.opened and _probe(m) == "verified"
    set_capabilities(m.broker, SimpleNamespace(name="ibkr", market_orders_for_options=False))
    assert m._credit_probe_state("put_credit_spread") == "pending"
    st = m.get(out.opened)
    run(m._credit_probe_latch(st, "ibkr probe"))
    assert m.meta["credit_probe"]["alpaca"]["state"] == "verified"
    assert m.meta["credit_probe"]["ibkr"]["state"] == "latched"
    m.clear_credit_probe_latch(by="owner")
    assert set(m.meta["credit_probe"]) == {"alpaca"} and m._credit_probe_state("put_credit_spread") == "pending"
    set_capabilities(m.broker, None)
    assert m._credit_probe_state("put_credit_spread") == "verified"
