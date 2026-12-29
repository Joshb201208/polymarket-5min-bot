"""Stage 2 item 4: exposure gate, durable reservations, daily loss latch and first-live
checkpoint (stage2_risk; Risk ruling 133b1567, ramp addendum e4f32657). Synthetic numbers."""

from __future__ import annotations

import asyncio
import enum
import sys
import threading
import types
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as N

import pytest

from stock_agent.ibkr import stage2_risk as r
from stock_agent.ibkr.calendar import ET
from stock_agent.ibkr.entry_fence import FenceOrder, FenceRefused
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.stage2_envelope import STEPS

D = Decimal
DAY1, DAY2 = date(2026, 12, 29), date(2026, 12, 30)
DAY_NOV24 = date(2026, 11, 24)


def _t(day: date, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=ET).astimezone(timezone.utc)


ENV = STEPS[1]                                    # item 1's pinned step-1 envelope
OPEN1 = _t(DAY1, 9, 30)


def snap(at=None, *, equity=D(10000), settled=D(10000), gross=D(0), held=None, working=(), unknown=(), gaps=()):
    return r.Snapshot(at or OPEN1 + timedelta(minutes=30), equity, settled, gross, dict(held or {}),
                      tuple(working), tuple(unknown), tuple(gaps))


def pdt_ok(day, trades=0, exposure=0):
    """Lead PDT rulings: passing live PDT inputs for ``day`` (a synthetic owner waiver
    reconfirmed at 09:00 New York that day, so every earlier session of the window is covered)."""
    from stock_agent.ibkr.pdt_gate import PdtInputs
    from stock_agent.ibkr.pdt_waiver import Waiver
    return PdtInputs(trades, exposure, Waiver(_t(day, 8, 0), _t(day, 9, 0), "ab" * 32))


def order(ref, cost, *, symbol="AAA", at=None, day=DAY1, buy=True, qty=D(10)):
    at = at or _t(day, 10, 0, 10)
    return FenceOrder(ref=ref, stage=2, buy=buy, sec_type="STK", currency="USD", qty=qty, cost=D(cost), ny_day=day,
                      symbol=symbol, order_type="LMT", limit=D(1), at=at, con_id=7, primary_exchange="NASDAQ",
                      tif="DAY", outside_rth=False)


@pytest.fixture
def store(tmp_path):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    yield s
    s.close()


def baseline(store, day=DAY1, nlv=D(10000), env=ENV):
    got = store.s2_observe(ny_day=day, nlv=nlv, at=_t(day, 9, 0), trusted=True, reconciled=True, env=env)
    assert got["baseline"]


def reserve(store, o, s=None, env=ENV):
    store._s2_tx(lambda db: r.check_and_reserve(db, o, s or snap(at=o.at - timedelta(seconds=10)), env))


def settle_first(store, ref="first"):
    assert store.s2_release(ref, {"status": "Cancelled", "filled_qty": D(0), "filled_all_in": D(0),
                                  "executions_reconciled": True, "perm": 1}, at=_t(DAY1, 10, 1))
    assert store.s2_first_settle(ref, {"status": "Cancelled"}, at=_t(DAY1, 10, 1))


@pytest.fixture
def open_store(store):
    """Baseline for DAY1 and a settled (cancelled, unfilled) first entry."""
    baseline(store)
    reserve(store, order("first", 400))
    settle_first(store)
    return store


# ------------------------------------------------------------------ (a) exposure gate


def test_per_order_cap_is_inclusive(open_store):
    reserve(open_store, order("a", 1250))
    with pytest.raises(FenceRefused, match="per-order cap"):
        reserve(open_store, order("b", D("1250.01"), symbol="BBB"))


def test_no_scaling_into_one_symbol(open_store):
    with pytest.raises(FenceRefused, match="no scaling into one symbol"):
        reserve(open_store, order("a", 300), snap(held={"AAA": D(1000)}, gross=D(1000)))
    reserve(open_store, order("b", 250), snap(held={"AAA": D(1000)}, gross=D(1000)))
    with pytest.raises(FenceRefused, match="no scaling into one symbol"):          # the reservation counts now
        reserve(open_store, order("c", 1), snap(held={"AAA": D(1000)}, gross=D(1000)))


def test_gross_cap_is_the_lower_of_pct_and_usd_and_follows_lower_equity(open_store, tmp_path):
    held = {"AAA": D(1000), "BBB": D(1000), "CCC": D(1000)}
    reserve(open_store, order("a", 1000, symbol="DDD"), snap(held=held, gross=D(3000)))       # 4000 <= 5000
    low = SqliteOrderStore(tmp_path / "low.sqlite3")      # an account whose equity is 8000 today
    try:
        baseline(low, nlv=D(8000))
        reserve(low, order("first", 400, symbol="EEE"), snap(held=held, gross=D(3000), equity=D(8000)))
        settle_first(low)
        reserve(low, order("ok", 1000, symbol="DDD"), snap(held=held, gross=D(3000), equity=D(8000), settled=D(8000)))
        with pytest.raises(FenceRefused, match="exceed the gross cap"):                         # 50% of 8000
            reserve(low, order("b", 1, symbol="BBB"), snap(held=held, gross=D(3000), equity=D(8000)))
    finally:
        low.close()
    with pytest.raises(FenceRefused, match="exceed the gross cap"):        # USD cap binds on a large account
        reserve(open_store, order("c", 1001, symbol="CCC"),
                snap(held={"AAA": D(1000), "BBB": D(1000), "CCC": D(0)}, gross=D(3000), equity=D(100000)))


def test_gross_uses_the_larger_of_gpv_and_own_marks(open_store):
    with pytest.raises(FenceRefused, match="exceed the gross cap"):   # GPV includes positions we do not mark
        reserve(open_store, order("a", 100, symbol="EEE"), snap(gross=D(4950)))
    with pytest.raises(FenceRefused, match="exceed the gross cap"):   # price drift: own marks above GPV
        reserve(open_store, order("b", 100, symbol="EEE"),
                snap(gross=D(0), held={"AAA": D(1650), "BBB": D(1650), "CCC": D(1650)}))


def test_at_most_four_symbols_incl_working_unknown_and_reserved(open_store):
    held = {"AAA": D(100), "BBB": D(100)}
    reserve(open_store, order("c", 100, symbol="CCC"), snap(held=held, gross=D(200)))
    with pytest.raises(FenceRefused, match="more than 4"):
        reserve(open_store, order("e", 100, symbol="EEE"),
                snap(held=held, gross=D(200), unknown=[("lost", "?lost", D(50))]))
    reserve(open_store, order("d", 100, symbol="DDD"), snap(held=held, gross=D(200)))
    with pytest.raises(FenceRefused, match="more than 4"):
        reserve(open_store, order("e", 100, symbol="EEE"), snap(held=held, gross=D(200)))
    reserve(open_store, order("a2", 100, symbol="AAA"), snap(held=held, gross=D(200)))   # an existing symbol


def test_settled_usd_must_cover_pending_and_the_order(open_store):
    reserve(open_store, order("a", 600), snap(settled=D(1000)))
    with pytest.raises(FenceRefused, match="settled USD"):
        reserve(open_store, order("b", 401, symbol="BBB"), snap(settled=D(1000)))
    reserve(open_store, order("c", 400, symbol="BBB"), snap(settled=D(1000)))
    with pytest.raises(FenceRefused, match="settled USD"):                  # a working order counts too
        reserve(open_store, order("d", 1, symbol="CCC"), snap(settled=D(1100), working=[("w", "DDD", D(101))]))


def test_day_cap_counts_filled_amounts_and_sales_do_not_replenish(open_store):
    big = dict(equity=D(100000), settled=D(100000))
    for i, sym in enumerate(("AAA", "BBB", "CCC", "DDD")):
        reserve(open_store, order(f"r{i}", 1250, symbol=sym), snap(**big))
    with pytest.raises(FenceRefused, match="more than 4"):
        reserve(open_store, order("x", 1, symbol="EEE"), snap(**big))
    for i in range(4):
        assert open_store.s2_release(f"r{i}", {"status": "Filled", "filled_qty": D(10), "filled_all_in": D(1250),
                                               "executions_reconciled": True}, at=_t(DAY1, 11))
    # all four positions sold again (no holdings, no pending): today's 5000 is still spent
    assert r.day_used(open_store._db, DAY1) == D(5000)
    with pytest.raises(FenceRefused, match="today's new-entry debits"):
        reserve(open_store, order("y", 1, symbol="EEE"), snap(**big))


def test_day_usage_is_the_open_reservation_then_the_filled_amount(open_store):
    reserve(open_store, order("a", 1200))
    assert r.day_used(open_store._db, DAY1) == D(1200)            # (the settled first entry filled 0)
    assert open_store.s2_release("a", {"status": "Cancelled", "filled_qty": D(8), "filled_all_in": D(1000),
                                       "executions_reconciled": True}, at=_t(DAY1, 11))
    assert r.day_used(open_store._db, DAY1) == D(1000)


def test_day_cap_resets_on_the_next_ny_day(open_store):
    for i, sym in enumerate(("AAA", "BBB", "CCC", "DDD")):
        reserve(open_store, order(f"r{i}", 1250, symbol=sym), snap(equity=D(100000), settled=D(100000)))
    for i in range(4):
        open_store.s2_release(f"r{i}", {"status": "Filled", "filled_qty": D(10), "filled_all_in": D(1250),
                                        "executions_reconciled": True}, at=_t(DAY1, 15))
    baseline(open_store, DAY2, D(100000))
    o = order("n", 1000, symbol="AAA", day=DAY2)
    reserve(open_store, o, replace(snap(equity=D(100000), settled=D(100000)), at=o.at - timedelta(seconds=5)))


@pytest.mark.parametrize("bad, why", [
    (dict(gaps=("positions failed",)), "inputs unknown"),
    (dict(settled=None), "inputs unknown"),
    (dict(equity=None), "inputs unknown"),
    (dict(gross=None), "inputs unknown"),
])
def test_unknown_inputs_refuse(open_store, bad, why):
    with pytest.raises(FenceRefused, match=why):
        reserve(open_store, order("a", 100), snap(**bad))


@pytest.mark.parametrize("age", [timedelta(seconds=31), timedelta(seconds=-1), timedelta(hours=1)])
def test_stale_or_future_snapshot_refuses(open_store, age):
    o = order("a", 100)
    with pytest.raises(FenceRefused, match="snapshot is not"):
        reserve(open_store, o, snap(at=o.at - age))


def test_snapshot_and_order_ny_day_must_match(open_store):
    o = order("a", 100)
    with pytest.raises(FenceRefused, match="New York day"):
        reserve(open_store, replace(o, ny_day=DAY2))


@pytest.mark.parametrize("field, value", [
    ("max_order_usd", None), ("max_gross_pct", D(50)), ("loss_pct", D(2)), ("max_symbols", 4.0),
    ("max_symbols", 0), ("first_entry_usd", D(0)), ("max_day_usd", D("NaN")),
    ("max_gross_usd", D(5001)), ("max_symbols", 5), ("loss_usd", D(201)), ("first_entry_usd", D(501)),
    ("step", 9), ("parent_aon", False),
])
def test_missing_or_invalid_envelope_refuses(open_store, field, value):
    with pytest.raises(FenceRefused, match="envelope"):
        reserve(open_store, order("a", 100), env=replace(ENV, **{field: value}))


def test_only_bounded_opening_longs_are_reserved(open_store):
    with pytest.raises(FenceRefused, match="opening longs"):
        reserve(open_store, order("a", 100, buy=False))
    with pytest.raises(FenceRefused, match="bounded all-in"):
        reserve(open_store, replace(order("b", 100), cost=None))


# ------------------------------------------------------------------ (b) durable reservations


def test_reservation_is_in_the_callers_transaction(open_store):
    def tx(db):
        r.check_and_reserve(db, order("a", 100), snap(at=_t(DAY1, 10)), ENV)
        raise RuntimeError("the fence debit failed after the check")
    with pytest.raises(RuntimeError):
        open_store._s2_tx(tx)
    with open_store._lock:
        assert r.rollback_reason(open_store._db) == "Stage 2 risk state does not match its rollback witness"
    assert open_store.s2_reservation("a") is None             # this read makes the hold sticky
    # the witness was stamped BEFORE the caller's COMMIT (Risk on ee24ace): a rollback after
    # the check leaves it ahead of the DB = a sticky hard hold, never "witness behind = fine"
    with pytest.raises(FenceRefused, match="hard hold"):
        reserve(open_store, order("b", 100))


def test_a_reservation_is_never_sent_twice(open_store):
    reserve(open_store, order("a", 100))
    assert open_store.s2_reservation("a")["released_at"] is None
    with pytest.raises(FenceRefused, match="already holds"):
        reserve(open_store, order("a", 100))


def test_two_handles_never_reserve_past_the_cap(open_store, tmp_path):
    other = SqliteOrderStore(tmp_path / "orders.sqlite3")
    results = []

    def go(s, ref, sym):
        try:
            reserve(s, order(ref, 1200, symbol=sym), snap(settled=D(2000)))
            results.append(ref)
        except Exception as e:  # noqa: BLE001 - refusal or a locked DB: both = no send
            results.append(type(e).__name__)
    ts = [threading.Thread(target=go, args=(s, ref, sym)) for s, ref, sym in
          ((open_store, "p", "AAA"), (other, "q", "BBB"))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    other.close()
    assert sum(1 for x in results if x in ("p", "q")) <= 1
    assert sum(D(x["cost"]) for x in open_store.s2_reservations()) <= D(2000)


@pytest.mark.parametrize("disp", [
    {"status": "Inactive", "filled_qty": D(0), "filled_all_in": D(0), "executions_reconciled": True},
    {"status": "Submitted", "filled_qty": D(0), "filled_all_in": D(0), "executions_reconciled": True},
    {"status": "Cancelled", "filled_qty": D(0), "filled_all_in": D(0), "executions_reconciled": False},
    {"status": "Filled", "filled_qty": D(10), "filled_all_in": None, "executions_reconciled": True},
    {},
])
def test_ambiguous_disposition_keeps_the_reservation_across_restart(open_store, tmp_path, disp):
    reserve(open_store, order("a", 100))
    assert open_store.s2_release("a", disp, at=_t(DAY1, 11)) is False
    open_store.close()
    again = SqliteOrderStore(tmp_path / "orders.sqlite3")
    try:
        assert [x["ref"] for x in again.s2_reservations()] == ["a"]
        assert again.s2_release("a", {"status": "Filled", "filled_qty": D(10), "filled_all_in": D("100.5"),
                                      "executions_reconciled": True}, at=_t(DAY1, 12))
        assert again.s2_reservations() == []
        assert again.s2_release("a", {"status": "Filled"}, at=_t(DAY1, 12)) is False     # once
    finally:
        again.close()


@pytest.mark.parametrize("disp", [
    {"status": "Filled", "filled_qty": D(5), "filled_all_in": D(50)},       # Filled must be the whole order
    {"status": "Cancelled", "filled_qty": D(11), "filled_all_in": D(50)},   # more than ordered
    {"status": "Cancelled", "filled_qty": D(0), "filled_all_in": D(5)},     # no fill but an amount
    {"status": "Cancelled", "filled_qty": D(-1), "filled_all_in": D(0)},
])
def test_inconsistent_disposition_raises_and_keeps(open_store, disp):
    reserve(open_store, order("a", 100))
    with pytest.raises(ValueError):
        open_store.s2_release("a", dict(disp, executions_reconciled=True), at=_t(DAY1, 11))
    assert open_store.s2_reservation("a")["released_at"] is None


def test_unknown_ref_release_is_a_no_op(store):
    assert store.s2_release("nope", {"status": "Filled", "filled_qty": D(1), "filled_all_in": D(1),
                                     "executions_reconciled": True}) is False


# ------------------------------------------------------------------ (c) daily loss latch


def test_no_baseline_no_entries(store):
    with pytest.raises(FenceRefused, match="no trusted loss-latch baseline"):
        reserve(store, order("a", 100))


@pytest.mark.parametrize("kw", [
    dict(trusted=False), dict(reconciled=False), dict(nlv=None), dict(nlv=D(0)),
    dict(at=_t(DAY1, 9, 46)), dict(at=_t(DAY1, 3, 29)),
])
def test_baseline_needs_trusted_reconciled_data_inside_the_window(store, kw):
    args = dict(ny_day=DAY1, nlv=D(10000), at=_t(DAY1, 9, 0), trusted=True, reconciled=True, env=ENV)
    args.update(kw)
    assert store.s2_observe(**args)["baseline"] is False
    assert store.s2_latch(DAY1) is None


def test_baseline_window_edges(store):
    assert store.s2_observe(ny_day=DAY1, nlv=D(10000), at=_t(DAY1, 9, 45), trusted=True, reconciled=True,
                            env=ENV)["baseline"]


def test_trip_at_exactly_the_threshold_and_persist_across_restart(store, tmp_path):
    baseline(store)
    obs = dict(ny_day=DAY1, trusted=True, reconciled=True, env=ENV)
    assert store.s2_observe(nlv=D("9800.01"), at=_t(DAY1, 11), **obs)["tripped"] is False
    got = store.s2_observe(nlv=D(9800), at=_t(DAY1, 12), **obs)
    assert got == {"tripped": True, "new_trip": True, "baseline": True}
    assert store.s2_observe(nlv=D(11000), at=_t(DAY1, 13), **obs)["tripped"] is True     # never reopens today
    store.close()
    again = SqliteOrderStore(tmp_path / "orders.sqlite3")
    try:
        assert "tripped" in again.s2_latch_reason(DAY1)
        with pytest.raises(FenceRefused, match="tripped"):
            reserve(again, order("a", 100, at=_t(DAY1, 13, 0, 5)))
    finally:
        again.close()


def test_threshold_is_the_lesser_of_pct_and_usd_at_baseline(store):
    baseline(store, nlv=D(5000))
    assert D(store.s2_latch(DAY1)["threshold"]) == D(100)
    assert store.s2_observe(ny_day=DAY1, nlv=D(4900), at=_t(DAY1, 11), trusted=True, reconciled=True,
                            env=ENV)["tripped"]


def test_flows_adjust_the_decline(store):
    baseline(store)
    store.s2_record_flow(D(500), by="owner", at=_t(DAY1, 10))
    obs = dict(ny_day=DAY1, trusted=True, reconciled=True, env=ENV)
    assert store.s2_observe(nlv=D(10301), at=_t(DAY1, 11), **obs)["tripped"] is False
    assert store.s2_observe(nlv=D(10300), at=_t(DAY1, 12), **obs)["tripped"] is True     # 10000+500-10300
    with pytest.raises(ValueError):
        store.s2_record_flow(D(0), by="owner", at=_t(DAY1, 10))
    with pytest.raises(ValueError):
        store.s2_record_flow(D(1), by=" ", at=_t(DAY1, 10))


def test_a_withdrawal_recorded_before_the_baseline_does_not_count(store):
    store.s2_record_flow(D(-1000), by="owner", at=_t(DAY1, 8))
    baseline(store)
    assert store.s2_observe(ny_day=DAY1, nlv=D(9801), at=_t(DAY1, 11), trusted=True, reconciled=True,
                            env=ENV)["tripped"] is False


def test_stale_observation_neither_trips_nor_clears(store):
    baseline(store)
    obs = dict(ny_day=DAY1, reconciled=True, env=ENV)
    assert store.s2_observe(nlv=D(1), at=_t(DAY1, 11), trusted=False, **obs)["tripped"] is False
    assert store.s2_observe(nlv=None, at=_t(DAY1, 11), trusted=True, **obs)["tripped"] is False
    assert D(store.s2_latch(DAY1)["last_nlv"]) == D(10000)
    store.s2_observe(nlv=D(9700), at=_t(DAY1, 12), trusted=True, **obs)
    assert store.s2_observe(nlv=None, at=_t(DAY1, 13), trusted=True, **obs)["tripped"] is True


def test_the_send_check_refuses_on_a_fresh_decline_before_any_observe(open_store):
    with pytest.raises(FenceRefused, match="threshold is reached"):
        reserve(open_store, order("a", 100), snap(equity=D(9800)))
    assert open_store.s2_latch_reason(DAY1) is None     # the durable trip is written by observe


def test_day_rollover_needs_a_fresh_trusted_reconciled_baseline(store):
    baseline(store)
    store.s2_observe(ny_day=DAY1, nlv=D(9000), at=_t(DAY1, 12), trusted=True, reconciled=True, env=ENV)
    assert "tripped" in store.s2_latch_reason(DAY1)
    assert "no trusted loss-latch baseline" in store.s2_latch_reason(DAY2)
    assert store.s2_observe(ny_day=DAY2, nlv=D(9000), at=_t(DAY2, 9), trusted=True, reconciled=False,
                            env=ENV)["baseline"] is False
    assert store.s2_latch_reason(DAY2) is not None
    baseline(store, DAY2, D(9000))
    assert store.s2_latch_reason(DAY2) is None
    assert D(store.s2_latch(DAY2)["threshold"]) == D(180)          # 2% of the new opening equity


class FakeClient:
    def __init__(self, store, now, env=ENV, frozen=None, protection=None):
        self.orders, self._now, self._env, self._frozen = store, now, env, frozen
        self.cancelled: list[str] = []
        self._protection = protection
        self.session = N(connection_generation=1, entry_blocks={})
        self.evidence_over: dict = {}
        self.during_read = None                        # a hook run inside the awaited read

    def now(self):
        return self._now

    def stage2_envelope(self):
        return self._env                               # item 1: Envelope or None

    def reconcile_freeze_reason(self):
        return self._frozen

    async def cancel_working_entries(self, reason):
        self.cancelled.append(reason)

    async def bracket_protection(self, symbol):
        return self._protection                        # item 2: Protection or None

    async def bracket_evidence(self, ref):
        """The integration owner's single-stop read (blocker 5 S3), synthetic and exact."""
        if self._protection is None:
            return None
        res = self.orders.s2_reservation(ref) or {}
        q = D(str(res.get("filled_qty") or 0))
        ev = {"state": self._protection, "why": "", "ref": ref, "symbol": res.get("symbol"),
              "con_id": res.get("con_id"), "parent_id": 11, "parent_perm": 9011, "stop_id": 13, "stop_perm": 9013,
              "stop_remaining": q, "position": q, "generation": self.session.connection_generation}
        ev.update(self.evidence_over)
        if self.during_read is not None:
            self.during_read(self)
        return ev


def _summary(nlv):
    return N(rows={("NetLiquidation", "USD"): N(value=str(nlv), currency="USD")})


def test_observe_baselines_trips_and_cancels_working_entries(store):
    c = FakeClient(store, _t(DAY1, 9))
    asyncio.run(r.observe(c, _summary(10000), _t(DAY1, 9)))
    assert r.loss_latch_reason(c) is None and c.cancelled == []
    c._now = _t(DAY1, 12)
    asyncio.run(r.observe(c, _summary(9799), _t(DAY1, 12)))
    assert "tripped" in r.loss_latch_reason(c) and c.cancelled == ["daily loss latch"]


def test_observe_without_reconcile_sets_no_baseline(store):
    c = FakeClient(store, _t(DAY1, 9), frozen="reconnecting")
    asyncio.run(r.observe(c, _summary(10000), _t(DAY1, 9)))
    assert "no trusted loss-latch baseline" in r.loss_latch_reason(c)


def test_observe_without_an_envelope_is_a_no_op(store):
    c = FakeClient(store, _t(DAY1, 9), env=None)
    asyncio.run(r.observe(c, _summary(10000), _t(DAY1, 9)))
    assert store.s2_latch(DAY1) is None
    c.stage2_envelope = lambda: None                 # item 1 returns None when not enabled
    asyncio.run(r.observe(c, _summary(10000), _t(DAY1, 9)))
    assert store.s2_latch(DAY1) is None


def test_a_latch_write_failure_refuses_entries(store):
    c = FakeClient(store, _t(DAY1, 9))
    asyncio.run(r.observe(c, _summary(10000), _t(DAY1, 9)))
    store.close()                                  # the next write fails
    asyncio.run(r.observe(c, _summary(10000), _t(DAY1, 10)))
    assert "could not be updated" in r.loss_latch_reason(c)


def test_loss_latch_reason_without_s2_store_refuses():
    c = FakeClient(N(), _t(DAY1, 9))
    assert "unreadable" in r.loss_latch_reason(c)


# ------------------------------------------------------------------ (d) first-live checkpoint


def test_first_entry_is_capped_at_500_all_in(store):
    baseline(store)
    with pytest.raises(FenceRefused, match="first-entry all-in limit"):
        reserve(store, order("first", D("500.01")))
    reserve(store, order("first", 500))
    assert store.s2_first()["ref"] == "first"


def test_no_second_entry_until_the_first_is_settled(store):
    baseline(store)
    reserve(store, order("first", 400))
    c = FakeClient(store, _t(DAY1, 10, 30))
    assert "not reconciled" in r.first_entry_block(c)
    with pytest.raises(FenceRefused, match="not reconciled"):
        reserve(store, order("second", 100, symbol="BBB"))
    assert asyncio.run(r.settle_first_entry(c)) is False          # reservation still open
    store.s2_release("first", {"status": "Inactive", "filled_qty": D(0), "filled_all_in": D(0),
                               "executions_reconciled": True})
    assert asyncio.run(r.settle_first_entry(c)) is False          # not definitive
    store.s2_release("first", {"status": "Cancelled", "filled_qty": D(0), "filled_all_in": D(0),
                               "executions_reconciled": True}, at=_t(DAY1, 10, 20))
    assert asyncio.run(r.settle_first_entry(c)) is True           # nothing filled: the checkpoint is voided
    assert r.first_entry_block(c) is None and store.s2_first() is None
    with pytest.raises(FenceRefused, match="first-entry all-in limit"):   # ... and carries to the next entry
        reserve(store, order("second", 1250, symbol="BBB", at=_t(DAY1, 10, 30)))
    reserve(store, order("second", 450, symbol="BBB", at=_t(DAY1, 10, 30)))
    assert store.s2_first()["ref"] == "second"


@pytest.fixture
def protection_enum():
    from stock_agent.ibkr.bracket import Protection      # item 2's real enum
    return Protection


def _filled_first(store, qty=D(10), status="Filled"):
    baseline(store)
    reserve(store, order("first", 400))
    store.s2_release("first", {"status": status, "filled_qty": qty, "filled_all_in": D("398.2") * qty / 10,
                               "executions_reconciled": True}, at=_t(DAY1, 10, 20))


@pytest.mark.parametrize("state, settled", [("PROTECTED", True), ("UNPROTECTED", False), ("UNKNOWN", False),
                                            ("PENDING", False), ("CLOSED", False)])
def test_a_filled_first_entry_is_discharged_only_by_the_operator_confirm(store, protection_enum, state, settled):
    _filled_first(store)
    c = FakeClient(store, _t(DAY1, 10, 30), protection=getattr(protection_enum, state))
    assert asyncio.run(r.settle_first_entry(c)) is False            # the gate never auto-discharges
    assert "confirm-first-entry" in r.first_entry_block(c)
    with pytest.raises(FenceRefused, match="not reconciled"):
        reserve(store, order("second", 100, symbol="BBB", at=_t(DAY1, 10, 31)))
    if settled:
        got = asyncio.run(r.confirm_first_entry(c, by="lead"))
        assert got["already"] is False and got["protection"] == "protected" and got["by"] == "lead"
        assert r.first_entry_block(c) is None
        reserve(store, order("second", 1250, symbol="BBB", at=_t(DAY1, 10, 32)))   # step-1 caps from here
    else:
        with pytest.raises(r.FirstEntryRefused, match="protective stop is"):
            asyncio.run(r.confirm_first_entry(c, by="lead"))
        assert "not reconciled" in r.first_entry_block(c)


def test_a_filled_first_entry_with_no_protection_read_stays_blocked(store, protection_enum):
    baseline(store)
    reserve(store, order("first", 400))
    store.s2_release("first", {"status": "Filled", "filled_qty": D(10), "filled_all_in": D("398.2"),
                               "executions_reconciled": True}, at=_t(DAY1, 10, 20))
    c = FakeClient(store, _t(DAY1, 10, 30), protection=None)
    assert asyncio.run(r.settle_first_entry(c)) is False
    with pytest.raises(r.FirstEntryRefused, match="no protection evidence"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    assert "not reconciled" in r.first_entry_block(c)


def test_first_entry_state_survives_restart(store, tmp_path):
    baseline(store)
    reserve(store, order("first", 400))
    store.close()
    again = SqliteOrderStore(tmp_path / "orders.sqlite3")
    try:
        assert "not reconciled" in r.first_entry_block(FakeClient(again, _t(DAY1, 11)))
    finally:
        again.close()


# ------------------------------------------------------------------ snapshot (fake client reads)


class SnapClient:
    account = "U0000000"

    def __init__(self, *, positions=(), portfolio=(), opens=(), intents=None, fail=None, summary=None):
        self._p, self._o, self._fail = list(positions), list(opens), fail
        self._summary = summary or N(rows={(t, "USD"): N(value=v, currency="USD") for t, v in
                                           (("NetLiquidation", "10000"), ("SettledCash", "9000"),
                                            ("GrossPositionValue", "1000"))})
        self.ib = N(portfolio=lambda acct: list(portfolio))
        self.orders = N(open_intents=lambda: dict(intents or {}),
                        s2_send_trip=lambda **kw: {"tripped": False, "new_trip": False})

    async def _account_view(self):
        if self._fail == "account":
            raise TimeoutError
        return [], self._summary, _t(DAY1, 10)

    async def _check_clock(self):
        return _t(DAY1, 10, 0, 1)

    clock_proof = (1, 1, 0)        # positive clock evidence from the check (Risk R5)
    proof_now = (1, 1, 0)          # the client's current clock state

    async def _check_clock_proven(self):
        return _t(DAY1, 10, 0, 1), self.clock_proof

    def _clock_proof_ok(self, proof):
        return proof is not None and proof == self.proof_now

    async def _positions(self):
        return self._p

    async def _refresh_open(self):
        return self._o

    def _open_debit(self, t):
        return t.debit


def _stk(sym, con):
    return N(secType="STK", symbol=sym, localSymbol=sym, conId=con, currency="USD", primaryExchange="NASDAQ")


def _trade(sym, ref, status, debit):
    return N(contract=_stk(sym, 9), order=N(orderRef=ref, action="BUY"), orderStatus=N(status=status), log=[],
             debit=debit)


def test_snapshot_without_clock_proof_is_a_gap():
    c = SnapClient()
    c.clock_proof = None                         # ambiguous socket / skew / no verdict
    s = asyncio.run(r.snapshot(c))
    assert "the gateway clock is not proven for this snapshot" in s.gaps


def test_snapshot_clock_proof_lapsing_during_its_reads_is_a_gap():
    c = SnapClient()
    real = c._refresh_open

    async def lapse():
        c.proof_now = (1, 1, 1)                  # a clock fault lands during the last await
        return await real()
    c._refresh_open = lapse
    s = asyncio.run(r.snapshot(c))
    assert "the gateway clock is not proven for this snapshot" in s.gaps


def _trip_spy(c, *, durable):
    calls = {"trip": 0, "cancel": 0, "latch": 0}

    def trip(**kw):
        calls["trip"] += 1
        return {"tripped": True, "new_trip": True}

    def latch(day):
        calls["latch"] += 1
        return {"session": day.isoformat(), "tripped_at": "2027-01-04T15:00:00+00:00" if durable else None}

    async def cancel(reason):
        calls["cancel"] += 1
    c.orders.s2_send_trip, c.orders.s2_latch, c.cancel_working_entries = trip, latch, cancel
    return calls


def test_unproven_snapshot_makes_no_new_trip_and_no_cancel():
    """Risk R12: an unproven snapshot never measures the latch on its dated NLV."""
    c = SnapClient()
    c.clock_proof = None
    calls = _trip_spy(c, durable=False)
    s = asyncio.run(r.snapshot(c))
    assert "the gateway clock is not proven for this snapshot" in s.gaps
    assert calls["trip"] == 0 and calls["cancel"] == 0


def test_unproven_snapshot_still_retries_an_already_durable_trips_cancel():
    """Risk R12: a trip already durable for that day keeps retrying its cancel (no write)."""
    c = SnapClient()
    c.clock_proof = None
    calls = _trip_spy(c, durable=True)
    asyncio.run(r.snapshot(c))
    assert calls["trip"] == 0 and calls["latch"] == 1 and calls["cancel"] == 1


def test_proven_snapshot_still_measures_the_send_time_trip():
    c = SnapClient()
    calls = _trip_spy(c, durable=False)
    asyncio.run(r.snapshot(c))
    assert calls["trip"] == 1 and calls["cancel"] == 1


def test_snapshot_reads_marks_working_and_unknown():
    pos = [N(account="U0000000", contract=_stk("AAA", 1), position=10, avgCost=90),
           N(account="U9999999", contract=_stk("ZZZ", 2), position=10, avgCost=1)]
    pf = [N(contract=_stk("AAA", 1), marketValue=1000)]
    opens = [_trade("BBB", "w1", "Submitted", (D(300), D(300))), _trade("CCC", "w2", "Filled", (D(1), D(1)))]
    s = asyncio.run(r.snapshot(SnapClient(positions=pos, portfolio=pf, opens=opens,
                                          intents={"w1": (D(300), D(0)), "lost": (D(50), D(0))})))
    assert s.gaps == () and s.at == _t(DAY1, 10) and s.ny_day == DAY1
    assert (s.equity, s.settled_usd, s.gross_long) == (D(10000), D(9000), D(1000))
    assert s.held == {"AAA": D(1000)}
    assert s.working == (("w1", "BBB", D(300)),)
    assert s.unknown == (("lost", "?lost", D(50)),)


@pytest.mark.parametrize("kw, gap", [
    (dict(fail="account"), "snapshot failed"),
    (dict(positions=[N(account="U0000000", contract=_stk("AAA", 1), position=-1, avgCost=1)]), "short"),
    (dict(positions=[N(account="U0000000", contract=_stk("AAA", 1), position=1, avgCost=1)]), "no current mark"),
    (dict(opens=[_trade("BBB", "w", "Submitted", None)]), "no executable bound"),
    (dict(summary=N(rows={("NetLiquidation", "USD"): N(value="1", currency="USD")})), "SettledCash"),
    (dict(summary=N(rows={(t, "USD"): N(value="0", currency="USD") for t in
                          ("NetLiquidation", "SettledCash", "GrossPositionValue")})), "not positive"),
])
def test_snapshot_unknowns_are_gaps(kw, gap):
    s = asyncio.run(r.snapshot(SnapClient(**kw)))
    assert any(gap in g for g in s.gaps), s.gaps


# ------------------------------------------------------------------ client.get_account hook


@pytest.fixture
def marker(tmp_path):
    from tests.test_ibkr_equity import _MARKER, write_marker
    _MARKER["path"] = write_marker(tmp_path)
    yield
    _MARKER.clear()


def test_get_account_observes_the_latch_on_proven_refreshes_only(monkeypatch, marker):
    from tests.test_ibkr_entry_permit import _connected, run

    seen = []

    async def spy(client, summary, at):
        from stock_agent.ibkr.client import _usd
        seen.append((_usd(summary, "NetLiquidation"), at.tzinfo is not None))
    monkeypatch.setattr(r, "observe", spy)

    async def go():
        ib, c = await _connected()
        await c.get_account()
        assert c.session.permit is not None and len(seen) == 1 and seen[0][0] > 0 and seen[0][1]

        def flap(kind, rid):
            if kind == "summary":
                ib.push("AccountReady", "false")
                ib.push("AccountReady", "true")
        ib.after_end = flap
        await c.get_account()                      # not proven: no latch observation
        assert c.session.permit is None and len(seen) == 1
        await c.aclose()
    run(go())


def test_get_account_survives_an_observe_without_envelope(marker):
    from tests.test_ibkr_entry_permit import _connected, run

    async def go():
        _ib, c = await _connected()
        await c.get_account()                      # no stage2_envelope on this base: a no-op
        assert c.session.permit is not None
        await c.aclose()
    run(go())


@pytest.mark.parametrize("broken", ["missing", "raises"])
def test_a_missing_or_failing_observer_faults_the_latch_without_breaking_the_refresh(monkeypatch, marker,
                                                                                     broken):
    from tests.test_ibkr_entry_permit import _connected, run

    if broken == "missing":
        monkeypatch.delattr(r, "observe")
    else:
        async def boom(client, summary, at):
            raise RuntimeError("synthetic")
        monkeypatch.setattr(r, "observe", boom)

    async def go():
        _ib, c = await _connected()
        await c.get_account()
        assert c.session.permit is not None                # the refresh itself still proves
        assert "could not be updated" in (r.loss_latch_reason(c) or "")
        await c.aclose()
    run(go())


def test_repeated_non_definitive_checks_log_once_and_release_is_idempotent(store):
    baseline(store)
    reserve(store, order("a", 400))
    working = {"status": "Submitted", "filled_qty": D(0), "filled_all_in": D(0), "executions_reconciled": True}
    for _ in range(5):
        assert store.s2_release("a", working, at=_t(DAY1, 10, 1)) is False
    done = {"status": "Cancelled", "filled_qty": D(0), "filled_all_in": D(0), "executions_reconciled": True}
    assert store.s2_release("a", done, at=_t(DAY1, 10, 2)) is True
    assert store.s2_release("a", done, at=_t(DAY1, 10, 3)) is False       # already released: no-op
    kinds = [k for (k,) in store._db.execute("SELECT kind FROM s2_log WHERE ref='a' ORDER BY id")]
    assert kinds == ["reserve", "keep", "release"]


# ------------------------------------------------------------------ through item 2's real send path


def test_the_real_bracket_send_path_reserves_and_enforces_the_first_entry_cap(tmp_path, monkeypatch, marker):
    import tests.ibkr_mini_fake as f
    from tests.test_ibkr_stage2_bracket import _s2_client, _send
    from tests.test_ibkr_equity import run
    from stock_agent.broker import BrokerError

    monkeypatch.setattr(f, "NOW", datetime(2026, 11, 24, 14, 35, tzinfo=timezone.utc))   # 09:35 New York

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await c.get_account()                  # envelope + reconciled: the session baseline
        assert c.orders.s2_latch(DAY_NOV24)["baseline"] == "10000" and r.loss_latch_reason(c) is None
        with pytest.raises(BrokerError, match="first Stage 2 entry is over the first-entry all-in limit"):
            await _send(c, ref="sa-big", limit=600.0)          # one share (the launch cap), above 500
        assert ib.placed == [] and c.orders.s2_reservations() == []
        await _send(c, ref="sa-first")
        (res,) = c.orders.s2_reservations()
        assert res["ref"] == "sa-first" and res["released_at"] is None and len(ib.placed) == 2
        assert "not reconciled" in r.first_entry_block(c)
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ restart: conversion against a broker read


def _res(store, ref):
    return store.s2_reservation(ref)


@pytest.mark.parametrize("avg, want", [(D("45.5"), D("455.0")), (D("30"), D(400))])
def test_a_filled_position_from_an_earlier_session_converts_at_the_higher_amount(store, tmp_path, avg, want):
    baseline(store)
    reserve(store, order("a", 400))
    store.close()
    again = SqliteOrderStore(tmp_path / "orders.sqlite3")             # the nightly restart
    try:
        assert again.s2_convert("a", broker_qty=D(10), avg_cost=avg, protected=True, nothing_working=False,
                                at=_t(DAY2, 9, 40)) is True
        got = _res(again, "a")
        assert got["status"] == "FilledUnseen" and D(got["filled_qty"]) == 10 and D(got["filled_all_in"]) == want
        assert again.s2_reservations() == []                             # no longer pending: no double count
        assert again.s2_convert("a", broker_qty=D(10), avg_cost=avg, protected=True, nothing_working=False,
                                at=_t(DAY2, 9, 41)) is False             # idempotent
    finally:
        again.close()


def test_nothing_owned_and_nothing_working_converts_at_the_reserved_amount(store):
    baseline(store)
    reserve(store, order("a", 400))
    assert store.s2_convert("a", broker_qty=D(0), avg_cost=None, protected=False, nothing_working=True,
                            at=_t(DAY2, 9, 40))
    got = _res(store, "a")
    assert got["status"] == "ClosedUnseen" and D(got["filled_all_in"]) == 400
    assert r.day_used(store._db, DAY1) == 400                           # the day cap keeps the full amount


@pytest.mark.parametrize("kw", [
    dict(broker_qty=D(9), avg_cost=D(40), protected=True, nothing_working=False),     # not the AON qty
    dict(broker_qty=D(11), avg_cost=D(40), protected=True, nothing_working=False),    # not ours alone
    dict(broker_qty=D(10), avg_cost=D(40), protected=False, nothing_working=False),   # unprotected
    dict(broker_qty=D(10), avg_cost=None, protected=True, nothing_working=False),     # avgCost unknown
    dict(broker_qty=D(10), avg_cost=D(0), protected=True, nothing_working=False),
    dict(broker_qty=D(10), avg_cost=D("NaN"), protected=True, nothing_working=False),
    dict(broker_qty=None, avg_cost=D(40), protected=True, nothing_working=True),      # position unknown
    dict(broker_qty=D(-10), avg_cost=D(40), protected=True, nothing_working=True),
    dict(broker_qty=D(0), avg_cost=None, protected=False, nothing_working=False),     # a leg may be working
])
def test_anything_unproven_keeps_the_reservation_and_logs_once(store, kw):
    baseline(store)
    reserve(store, order("a", 400))
    for _ in range(3):
        assert store.s2_convert("a", at=_t(DAY2, 9, 40), **kw) is False
    assert [x["ref"] for x in store.s2_reservations()] == ["a"]
    kinds = [k for (k,) in store._db.execute("SELECT kind FROM s2_log WHERE ref='a' ORDER BY id")]
    assert kinds == ["reserve", "keep"]


def test_a_converted_first_entry_settles_only_when_protected(store, protection_enum):
    baseline(store)
    reserve(store, order("first", 400))
    assert store.s2_convert("first", broker_qty=D(10), avg_cost=D(40), protected=True, nothing_working=False,
                            at=_t(DAY2, 9, 40))
    baseline(store, day=DAY2)                                       # the next session's baseline
    c = FakeClient(store, _t(DAY2, 9, 41), protection=protection_enum.UNKNOWN)
    assert asyncio.run(r.settle_first_entry(c)) is False
    with pytest.raises(r.FirstEntryRefused, match="protective stop is unknown"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    c = FakeClient(store, _t(DAY2, 9, 42), protection=protection_enum.PROTECTED)
    assert asyncio.run(r.settle_first_entry(c)) is False
    assert asyncio.run(r.confirm_first_entry(c, by="lead"))["status"] == "FilledUnseen"
    assert r.first_entry_block(c) is None


@pytest.mark.parametrize("intent_ref", ["a", "a-tp", "a-sl"])
def test_nothing_owned_with_an_unresolved_intent_stays_held(store, intent_ref):
    baseline(store)
    reserve(store, order("a", 400))
    store.reserve_intent(intent_ref, D(400), D(0), at=_t(DAY1, 10, 0, 20))
    assert store.s2_convert("a", broker_qty=D(0), avg_cost=None, protected=False, nothing_working=True,
                            at=_t(DAY2, 9, 40)) is False
    store.resolve_intent(intent_ref, why="synthetic", at=_t(DAY2, 9, 41))
    assert store.s2_convert("a", broker_qty=D(0), avg_cost=None, protected=False, nothing_working=True,
                            at=_t(DAY2, 9, 42)) is True


def test_conversion_and_release_audit_rows_name_their_source(store):
    import json
    baseline(store)
    reserve(store, order("first", 400))
    settle_first(store)
    reserve(store, order("a", 400))
    reserve(store, order("b", 400, symbol="BBB"))
    store.s2_convert("a", broker_qty=D(10), avg_cost=D(45), protected=True, nothing_working=False, at=_t(DAY2, 9, 40))
    store.s2_release("b", {"status": "Filled", "filled_qty": D(10), "filled_all_in": D(401),
                           "executions_reconciled": True, "perm": 5, "source": "journal"}, at=_t(DAY2, 9, 41))
    rows = {ref: (k, json.loads(d)) for k, ref, d in store._db.execute(
        "SELECT kind, ref, detail FROM s2_log WHERE kind IN ('convert','release')")}
    assert rows["a"][0] == "convert" and rows["a"][1]["source"] == "avgCost" and rows["a"][1]["all_in"] == "450"
    assert rows["a"][1]["avg_cost"] == "45" and rows["a"][1]["reserved"] == "400"
    assert rows["b"][0] == "release" and rows["b"][1]["source"] == "journal"


# ------------------------------------------------------------------ first-entry operator confirm (lead, 28 Dec)


def test_confirm_refuses_an_unsettled_reservation(store, protection_enum):
    baseline(store)
    reserve(store, order("first", 400))
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED)
    with pytest.raises(r.FirstEntryRefused, match="not settled"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    store.s2_release("first", {"status": "Filled", "filled_qty": D(10), "filled_all_in": None,
                               "executions_reconciled": True}, at=_t(DAY1, 10, 20))     # fee missing: kept
    with pytest.raises(r.FirstEntryRefused, match="not settled"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))


def test_confirm_refuses_a_partial_fill(store, protection_enum):
    _filled_first(store, qty=D(4), status="Cancelled")
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED)
    with pytest.raises(r.FirstEntryRefused, match="exact quantity"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    assert asyncio.run(r.settle_first_entry(c)) is False             # filled > 0: never voided either
    assert "not reconciled" in r.first_entry_block(c)


def test_confirm_refuses_under_a_latch_freeze_or_entry_block(store, protection_enum):
    _filled_first(store)
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED, frozen="synthetic freeze")
    with pytest.raises(r.FirstEntryRefused, match="synthetic freeze"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED)
    c.session = N(entry_blocks={"bracket_echo": "x"})
    with pytest.raises(r.FirstEntryRefused, match="bracket_echo"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED)
    c._s2_latch_fault = "synthetic"
    with pytest.raises(r.FirstEntryRefused, match="loss latch"):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED)
    with pytest.raises(r.FirstEntryRefused, match="operator name"):
        asyncio.run(r.confirm_first_entry(c, by="  "))
    assert "not reconciled" in r.first_entry_block(c)


def test_confirm_is_idempotent_and_audited(store, protection_enum):
    import json
    _filled_first(store)
    c = FakeClient(store, _t(DAY1, 10, 30), protection=protection_enum.PROTECTED)
    assert asyncio.run(r.confirm_first_entry(c, by="lead"))["already"] is False
    again = asyncio.run(r.confirm_first_entry(c, by="someone"))
    assert again["already"] is True and again["ref"] == "first"
    rows = [json.loads(d) for (d,) in store._db.execute("SELECT detail FROM s2_log WHERE kind='first_settled'")]
    assert len(rows) == 1 and rows[0]["by"] == "lead" and rows[0]["protection"] == "protected"
    assert rows[0]["filled_qty"] == "10" and rows[0]["symbol"] == "AAA"


def test_confirm_with_no_first_entry_refuses(store):
    baseline(store)
    with pytest.raises(r.FirstEntryRefused, match="no first"):
        asyncio.run(r.confirm_first_entry(FakeClient(store, _t(DAY1, 10)), by="lead"))
