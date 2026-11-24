"""Slice D: the options desk ledger (nine tables, write API, mirror)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

import pytest

from stock_agent.options_book import KvOptionsStore, StructState
from stock_agent.options_ledger import (
    MIRROR_KEY, LedgerError, OptionsLedger, ledger_enabled, mirror_digest,
)
from stock_agent.state_store import StateStore
from tests.options_ledger_support import T0, WAVE1, leg_fill, make_store, open_filled, spec_for

TABLES = {"opt_structures", "opt_legs", "opt_orders", "opt_fills", "opt_events", "opt_signals", "opt_marks",
          "opt_lot_links", "opt_family_stage"}


@pytest.fixture
def led(tmp_path):
    store, ledger = make_store(tmp_path / "state.db")
    yield ledger
    store.close()


def _book(ledger):
    return KvOptionsStore(ledger.store).load()[0]


def test_flag_defaults_off():
    assert not ledger_enabled({})
    assert ledger_enabled({"OPTIONS_DESK_LEDGER": "1"})
    assert not ledger_enabled({"OPTIONS_DESK_LEDGER": "0"})


def test_migration_creates_nine_tables_and_leaves_core_alone(tmp_path):
    store, _ = make_store(tmp_path / "s.db")
    names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    views = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='view'")}
    assert TABLES <= names
    assert {"v_opt_closed", "v_opt_family_stage_current"} <= views
    assert store.get_meta("schema:options") == "1"
    assert store.get_meta("schema:core") == "1"
    store.close()
    # reopen: idempotent, and old code (no options registration) still opens the file
    plain = StateStore(tmp_path / "s.db")
    health = plain.open()
    assert health.ok and not health.quarantined
    plain.close()
    again, _ = make_store(tmp_path / "s.db")
    assert again.get_meta("schema:options") == "1"
    again.close()


def test_flag_off_registers_nothing(tmp_path):
    store = StateStore(tmp_path / "s.db")
    store.open()
    names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not (TABLES & names)
    store.close()


def test_open_prepared_then_filled(led):
    spec, order, sig = spec_for("call_debit_spread")
    sid = led.open_structure(spec, order, sig)
    s = led.get(sid)
    assert s["state"] == "pending" and s["qty_open"] == 0 and s["quote_grade"] == "indicative"
    (o,) = led.orders(sid)
    assert o["status"] == "prepared" and o["purpose"] == "open" and o["attempt"] == 1
    book = _book(led)
    assert [b.id for b in book] == [sid]
    assert book[0].st is StructState.PENDING and book[0].open_client_id == o["client_order_id"]
    assert book[0].strategy == "bull_call_spread" and book[0].width == 5.0
    # commitments while pending: max loss and the cash reserved, keyed by order id
    (cm,) = led.commitments()
    assert float(cm.max_loss) == 200.0 and float(cm.cash_reserved) == 200.0
    assert o["client_order_id"] in cm.order_ids

    led.order_submitted(o["client_order_id"], "bo-1")
    assert _book(led)[0].open_order_id == "bo-1"
    assert led.order_terminal(o["client_order_id"], "filled", 1, 1.95, ["e1"])
    assert not led.order_terminal(o["client_order_id"], "filled", 1, 1.95, ["e1"])  # replay
    s = led.get(sid)
    assert s["state"] == "open" and s["qty_open"] == 1 and s["entry_net"] == 1.95 and s["opened_at"]
    assert [e["kind"] for e in led.events(sid)] == ["open"]
    (cm,) = led.commitments()
    assert float(cm.cash_reserved) == 0 and float(cm.max_loss) == 200.0
    b = _book(led)[0]
    assert b.st is StructState.OPEN and b.entry_debit == 1.95 and b.direction == "bullish"


def test_quote_grade_and_stage_are_validated(led):
    spec, order, sig = spec_for("long_call")
    with pytest.raises(LedgerError):
        led.open_structure(spec, order, sig.__class__(quote_grade="live"))
    with pytest.raises(LedgerError):
        led.open_structure(spec.__class__(**{**spec.__dict__, "stage_at_entry": "yolo"}), order, sig)
    assert led.live() == []


def test_zero_fill_voids(led):
    spec, order, sig = spec_for("long_put")
    sid = led.open_structure(spec, order, sig)
    cid = led.orders(sid)[0]["client_order_id"]
    led.order_terminal(cid, "canceled", 0, None)
    assert led.get(sid)["state"] == "void"
    assert led.commitments() == ()
    assert _book(led)[0].st is StructState.VOID


def test_leg_fills_partial_open_then_terminal(led):
    spec, order, sig = spec_for("call_debit_spread", qty=2)
    sid = led.open_structure(spec, order, sig)
    cid = led.orders(sid)[0]["client_order_id"]
    long_c, short_c = (lg.contract for lg in spec.legs)
    assert led.record_fill(leg_fill(cid, long_c, 1, 3.00, 1))
    assert led.get(sid)["qty_open"] == 0  # half a unit is not a unit
    assert led.record_fill(leg_fill(cid, short_c, -1, 1.00, 2))
    assert not led.record_fill(leg_fill(cid, short_c, -1, 1.00, 2))  # same evidence id
    s = led.get(sid)
    assert s["qty_open"] == 1 and s["entry_net"] == 2.00 and s["state"] == "open"
    assert [e["kind"] for e in led.events(sid)] == ["partial_open"]
    led.order_terminal(cid, "filled", 2, 2.10, ["x"])
    s = led.get(sid)
    assert s["qty_open"] == 2 and s["entry_net"] == pytest.approx(2.10)
    assert [e["kind"] for e in led.events(sid)] == ["partial_open", "open"]


def _fill_legs(led, cid, fills, quotes):
    """Per-leg fills [(contract, signed qty, price)], then the terminal with fill-time quotes."""
    for n, (sym, q, px) in enumerate(fills):
        led.record_fill(leg_fill(cid, sym, q, px, n))
    units = min(abs(q) for _s, q, _p in fills)
    o = next(o for o in led.store.conn.execute("SELECT avg_net FROM opt_orders WHERE client_order_id=?", (cid,)))
    led.order_terminal(cid, "filled", units, o[0], [], leg_quotes={k: (*v, T0) for k, v in quotes.items()})


def test_debit_close_realises_and_scores_with_the_j_model(led):
    spec, order, sig = spec_for("call_debit_spread")
    c100, c105 = (lg.contract for lg in spec.legs)
    sid = led.open_structure(spec, order, sig)
    ocid = led.orders(sid)[0]["client_order_id"]
    _fill_legs(led, ocid, [(c100, 1, 3.00), (c105, -1, 1.00)], {c100: (2.90, 3.10), c105: (0.90, 1.10)})
    assert led.get(sid)["entry_net"] == 2.00
    cid = led.prepare_order(sid, "close", -3.00, {"order_class": "mleg"}, quote_grade="indicative",
                            mid_net=-3.00, natural_net=-2.80, reason="profit_target")
    assert led.get(sid)["state"] == "closing"
    assert _book(led)[0].close_client_id == cid
    led.order_submitted(cid, "bo-c")
    _fill_legs(led, cid, [(c100, -1, 4.00), (c105, 1, 1.00)], {c100: (3.90, 4.10), c105: (0.90, 1.10)})
    s = led.get(sid)
    assert s["state"] == "closed" and s["realised_usd"] == 100.0 and s["exit_net"] == -3.00
    # J v1, indicative lambda 0.5: open net -2.10 (vs paper -2.00), close +2.90 (vs 3.00),
    # fees at the $0.65 floor x 2 contracts x 2 sides; stress lambda 1 and fees doubled
    assert s["pnl_live_equiv_usd"] == pytest.approx(290 - 210 - 2.60)
    assert s["pnl_live_equiv_stress_usd"] == pytest.approx(280 - 220 - 5.20)
    assert s["fees_usd"] == pytest.approx(2.60) and s["live_equiv_reason"] is None
    (row,) = led.closed()
    assert row["r_multiple_raw"] == pytest.approx(0.5)
    assert row["r_multiple"] == pytest.approx(77.40 / 200)
    assert row["haircut_model"] == "options_haircut/v1"
    b = _book(led)[0]
    assert b.st is StructState.CLOSED and b.realized_pnl == 100.0 and b.exit_credit == 3.00


def test_unscorable_never_falls_back_to_paper(led):
    sid = open_filled(led, "long_call", fill_net=4.00)  # order-level fill only: no leg evidence
    cid = led.prepare_order(sid, "close", -5.0, {})
    led.order_terminal(cid, "filled", 1, -5.0, [])
    s = led.get(sid)
    assert s["realised_usd"] == 100.0
    assert s["pnl_live_equiv_usd"] is None and s["live_equiv_reason"].startswith("no leg fills")
    (row,) = led.closed()
    assert row["r_multiple"] is None


def test_stale_quote_is_unscorable(led):
    spec, order, sig = spec_for("long_put")
    (p100,) = (lg.contract for lg in spec.legs)
    sid = led.open_structure(spec, order, sig)
    ocid = led.orders(sid)[0]["client_order_id"]
    led.record_fill(leg_fill(ocid, p100, 1, 4.00, 0))
    led.order_terminal(ocid, "filled", 1, 4.00, [], leg_quotes={p100: (3.90, 4.10, T0 - timedelta(minutes=10))})
    cid = led.prepare_order(sid, "close", -4.0, {})
    led.record_fill(leg_fill(cid, p100, -1, 4.00, 0))
    led.order_terminal(cid, "filled", 1, -4.0, [], leg_quotes={p100: (3.90, 4.10, T0)})
    s = led.get(sid)
    assert s["pnl_live_equiv_usd"] is None and "stale" in s["live_equiv_reason"]


def test_credit_spread_sign(led):
    sid = open_filled(led, "put_credit_spread", fill_net=-1.50)
    cid = led.prepare_order(sid, "close", 0.50, {}, mid_net=0.50, natural_net=0.60)
    led.order_terminal(cid, "filled", 1, 0.50, [])
    s = led.get(sid)
    assert s["realised_usd"] == 100.0  # sold 1.50, bought back 0.50
    b = _book(led)[0]
    # the old shape hides the signed credit from 691e98a's debit-only rules
    assert b.strategy == "put_credit_spread" and b.entry_debit is None and b.direction is None and b.width is None


def test_partial_close_keeps_rest_open(led):
    sid = open_filled(led, "long_call", qty=3, fill_net=4.00)
    cid = led.prepare_order(sid, "close", -5.00, {})
    led.order_terminal(cid, "canceled", 1, -5.00, [])
    s = led.get(sid)
    assert s["state"] == "open" and s["qty_open"] == 2 and s["realised_usd"] == 100.0
    assert s["max_loss_open_usd"] == pytest.approx(800.0)
    assert [e["kind"] for e in led.events(sid)][-1] == "partial_close"
    b = _book(led)[0]
    assert b.qty == 2 and b.partial_qty == 1 and b.partial_pnl == 100.0 and b.max_loss == 800.0
    cid2 = led.prepare_order(sid, "close", -3.00, {})
    assert led.orders(sid)[-1]["attempt"] == 2
    led.order_terminal(cid2, "filled", 2, -3.00, [])
    s = led.get(sid)
    assert s["state"] == "closed" and s["realised_usd"] == pytest.approx(100.0 - 200.0)


def test_one_working_order_at_a_time(led):
    sid = open_filled(led, "long_call")
    led.prepare_order(sid, "close", -5.0, {})
    with pytest.raises(LedgerError):
        led.prepare_order(sid, "close", -5.0, {})


def test_expiry_resolves_all_legs(led):
    sid = open_filled(led, "iron_condor", fill_net=-2.00)
    for lg in led.get(sid)["legs"]:
        assert led.record_activity({"id": f"a-{lg['leg_no']}", "activity_type": "OPEXP", "symbol": lg["contract"],
                                    "qty": "1"})
    s = led.get(sid)
    assert s["state"] == "closed" and s["realised_usd"] == 200.0 and s["exit_reason"] == "expiry"
    assert not led.record_activity({"id": "a-0", "activity_type": "OPEXP", "symbol": s["legs"][0]["contract"],
                                    "qty": "1"})
    assert not led.record_activity({"id": "t", "activity_type": "OPTRD", "symbol": "GGG", "qty": "100"})


def test_assignment_leaves_long_and_flags_repair(led):
    sid = open_filled(led, "put_credit_spread", fill_net=-1.50)
    short = next(lg for lg in led.get(sid)["legs"] if lg["open_side"] == "sell")
    assert led.record_activity({"id": "asn", "activity_type": "OPASN", "symbol": short["contract"], "qty": "1"},
                               underlying_price=92.0)
    s = led.get(sid)
    # short 95 put assigned at 92 -> intrinsic 3.00 owed; the long 90 put is left and the shares need repair
    assert s["state"] == "repair"
    b = _book(led)[0]
    assert [lg.symbol for lg in b.legs] == [lg["contract"] for lg in s["legs"] if lg["open_side"] == "buy"]
    long_leg = next(lg for lg in s["legs"] if lg["open_side"] == "buy")
    led.record_activity({"id": "exp", "activity_type": "OPEXP", "symbol": long_leg["contract"], "qty": "1"})
    s = led.get(sid)
    assert s["state"] == "closed" and s["realised_usd"] == pytest.approx(-150.0)


def test_activity_without_price_goes_unknown(led):
    sid = open_filled(led, "long_call")
    c = led.get(sid)["legs"][0]["contract"]
    assert led.record_activity({"id": "x", "activity_type": "OPEXC", "symbol": c, "qty": "1"})
    assert led.get(sid)["state"] == "unknown"
    assert _book(led)[0].st is StructState.UNKNOWN


def test_marks_feed_mae_mfe(led):
    sid = open_filled(led, "long_straddle", fill_net=8.00)
    d0 = date(2026, 11, 23)
    led.upsert_mark(sid, d0, 7.00, "mid")
    led.upsert_mark(sid, d0 + timedelta(days=1), 10.00, "mid")
    led.upsert_mark(sid, d0 + timedelta(days=2), None, "untrusted")
    led.upsert_mark(sid, d0, 6.50, "mid")  # same session: replaced
    assert [m["unrealised_usd"] for m in led.marks(sid)] == [-150.0, 200.0, None]
    cid = led.prepare_order(sid, "close", -9.0, {})
    led.order_terminal(cid, "filled", 1, -9.0, [])
    (row,) = led.closed(family="long_straddle")
    assert row["mae_usd"] == -150.0 and row["mfe_usd"] == 200.0 and row["held_days"] is not None
    assert row["iv_rank"] == 40.0 and row["slippage_entry_net"] == 0.0


def test_family_stage_latest_wins(tmp_path):
    now = [T0]
    store, led = make_store(tmp_path / "s.db", clock=lambda: now[0])
    led.set_family_stage("iron_condor", "probation", "default", {})
    now[0] = T0 + timedelta(days=50)
    led.set_family_stage("iron_condor", "active", ">=30 trades, >=6 weeks, +0.12R", {"n": 30})
    assert led.family_stages() == {"iron_condor": "active"}
    assert led.stage_of("long_call") == "probation"
    store.close()


def test_protective_put_links_lot(led):
    sid = open_filled(led, "protective_put")
    row = led.store.conn.execute("SELECT position_id, role, shares FROM opt_lot_links WHERE structure_id=?",
                                 (sid,)).fetchone()
    assert tuple(row) == ("pos-kkk-1", "protects", 100)
    assert led.end_lot_link("pos-kkk-1") == 1


def test_mirror_is_atomic_with_the_tables(led, monkeypatch):
    spec, order, sig = spec_for("long_call")

    def boom(self, c):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(OptionsLedger, "_write_mirror", boom)
    with pytest.raises(sqlite3.OperationalError):
        led.open_structure(spec, order, sig)
    monkeypatch.undo()
    assert led.live() == [] and led.store.kv_get(MIRROR_KEY) is None


def test_mirror_keeps_old_cooldowns_meta_and_foreign_structures(led):
    led.store.kv_set(MIRROR_KEY, {"schema": 1, "structures": [], "cooldowns": {"ZZZ": {
        "underlying": "ZZZ", "consecutive_losses": 1, "until": "2026-11-30", "history": []}},
        "meta": {"note": "kept"}})
    open_filled(led, "long_call")
    blob = led.store.kv_get(MIRROR_KEY)
    assert blob["meta"] == {"note": "kept"} and "ZZZ" in blob["cooldowns"]
    structs, cds, meta = KvOptionsStore(led.store).load()
    assert cds["ZZZ"].consecutive_losses == 1


def test_every_wave1_family_decodes_in_the_old_shape(led):
    for fam in WAVE1:
        open_filled(led, fam)
    book = _book(led)
    assert len(book) == len(WAVE1)
    legacy = {"long_call": "long_call", "long_put": "long_put", "call_debit_spread": "bull_call_spread",
              "put_debit_spread": "bear_put_spread"}
    for b in book:
        fam = next(f for f in WAVE1 if WAVE1[f][0] == b.underlying)
        assert b.source in ("scan", "news")
        assert b.st is StructState.OPEN
        assert b.strategy == legacy.get(fam, fam)
        if fam not in legacy:
            assert b.strat.value == "unknown" and b.entry_debit is None and b.direction is None
        assert sum(abs(v) for v in b.expected_positions().values()) == len(WAVE1[fam][2])


def test_closed_rows_leave_the_mirror_after_30_days(tmp_path):
    now = [T0]
    store, led = make_store(tmp_path / "s.db", clock=lambda: now[0])
    sid = open_filled(led, "long_call")
    cid = led.prepare_order(sid, "close", -4.0, {})
    led.order_terminal(cid, "filled", 1, -4.0, [])
    assert [b.id for b in _book(led)] == [sid]
    now[0] = T0 + timedelta(days=31)
    open_filled(led, "long_put")
    assert sid not in [b.id for b in _book(led)]
    store.close()


def test_foreign_write_is_detected(led):
    sid = open_filled(led, "iron_condor")
    assert not led.foreign_mirror()
    blob = led.store.kv_get(MIRROR_KEY)
    blob["structures"][0]["state"] = "closing"
    blob["structures"][0]["close_client_id"] = "sa-opt-close-x-1-abc"
    blob["structures"].append({"id": "adopted-1", "source": "adopted", "state": "repair"})
    led.store.kv_set(MIRROR_KEY, blob)
    assert led.foreign_mirror()
    ch = led.foreign_changes()
    assert ch["changed"] == [sid] and ch["added"] == ["adopted-1"]
    led.acknowledge_mirror()
    assert not led.foreign_mirror()
    assert mirror_digest(led.store.kv_get(MIRROR_KEY)) == json.loads(
        led.store.conn.execute("SELECT value_json FROM kv WHERE key='options.desk.mirror_sha256'").fetchone()[0])


def test_import_book_takes_over_old_structures(led):
    from tests.options_ledger_support import leg
    old = {"id": "old-1", "underlying": "AAA", "strategy": "bull_call_spread", "direction": "bullish", "qty": 1,
           "expiry": "2026-12-24", "state": "open", "source": "scan", "entry_debit": 2.0, "width": 5.0,
           "max_loss": 200.0, "open_client_id": "sa-opt-open-old-1-1-abc", "open_order_id": "bo-old",
           "legs": [{"symbol": lg.contract, "side": lg.open_side, "type": lg.right, "strike": lg.strike,
                     "expiry": "2026-12-24", "ratio": 1}
                    for lg in (leg("AAA", "call", 100, "buy"), leg("AAA", "call", 105, "sell"))]}
    led.store.kv_set(MIRROR_KEY, {"schema": 1, "structures": [old], "cooldowns": {}, "meta": {}})
    assert led.import_book() == ["old-1"]
    assert led.import_book() == []
    s = led.get("old-1")
    assert s["family"] == "call_debit_spread" and s["entry_net"] == 2.0 and s["state"] == "open"
    (b,) = _book(led)
    assert b.id == "old-1" and b.open_client_id == "sa-opt-open-old-1-1-abc" and b.strategy == "bull_call_spread"
    cid = led.prepare_order("old-1", "close", -3.0, {})
    led.order_terminal(cid, "filled", 1, -3.0, [])
    assert led.get("old-1")["realised_usd"] == 100.0


def test_brake_round_trip_and_events_idempotent(led):
    state = {"schema": 1, "closes": [[3, "-120.00"]], "pause_through": 5, "pause_session": 3,
             "pause_rolling": "-120.00", "release_recorded": False, "session_latched": None,
             "last_observed": 3, "last_rolling": "-120.00"}
    ev = [("desk_rolling_pause_latched", "2026-11-23T21:00:00+00:00",
           {"session_index": 3, "rolling_pnl": "-120.00", "pause_through": 5})]
    led.save_brake(state, ev)
    led.save_brake(state, ev)
    assert led.load_brake() == state
    assert [e["kind"] for e in led.events()] == ["desk_rolling_pause_latched"]
    with pytest.raises(LedgerError):
        led.save_brake(state, [("open", "x", {})])


def test_single_leg_sub_mid_fill_is_stripped_and_no_order_level_fallback(tmp_path):
    """DEFECT-D-01 (slice L) under the R6 slice rule: a proved sub-mid paper fill is
    scored at J's model price, and an order with only order-level nets (no leg fill,
    no broker time) is unscorable rather than scored from its average."""
    store, ledger = make_store(tmp_path / "s.sqlite3")
    spec, order, sig = spec_for("long_call")
    (c,) = (lg.contract for lg in spec.legs)
    sid = ledger.open_structure(spec, order, sig)
    ocid = ledger.orders(sid)[0]["client_order_id"]
    ledger.record_fill(leg_fill(ocid, c, 1, 3.90, 0))  # under the 4.00 mid; indicative lambda .5 -> 4.025
    ledger.order_terminal(ocid, "filled", 1, 3.90, [], leg_quotes={c: (3.95, 4.05, T0)})
    cid = ledger.prepare_order(sid, "close", -5.00, {}, quote_grade="realtime", mid_net=-5.00, natural_net=-4.90)
    ledger.record_fill(leg_fill(cid, c, -1, 5.00, 0))  # realtime lambda .25 -> 4.9875
    ledger.order_terminal(cid, "filled", 1, -5.00, [], leg_quotes={c: (4.95, 5.05, T0)})
    row = ledger.get(sid)
    assert row["realised_usd"] == pytest.approx(110.0)
    assert row["pnl_live_equiv_usd"] == pytest.approx((4.9875 - 4.025) * 100 - 1.30)  # fee floor 2 x $0.65
    sid2 = open_filled(ledger, "long_call", fill_net=3.90)
    cid2 = ledger.prepare_order(sid2, "close", -5.0, {}, quote_grade="realtime", mid_net=-5.0, natural_net=-4.9)
    ledger.order_terminal(cid2, "filled", 1, -5.0)
    row2 = ledger.get(sid2)
    assert row2["pnl_live_equiv_usd"] is None and "no leg fills" in row2["live_equiv_reason"]


def test_family_stage_decisions_returns_the_current_row_with_evidence(tmp_path):
    clock = [T0]
    store, led = make_store(tmp_path / "s.sqlite3", clock=lambda: clock[0])
    assert led.family_stage_decisions() == {}
    led.set_family_stage("long_call", "probation", "start", {"n": 0})
    clock[0] = T0 + timedelta(days=30)
    led.set_family_stage("long_call", "active", "R6 promote", {"n": 30, "lb_r": 0.12}, decided_by="rule")
    led.set_family_stage("iron_condor", "paused", "bug check", {"ids": ["s1"]}, decided_by="owner")
    d = led.family_stage_decisions()
    assert d["long_call"]["stage"] == "active" and d["long_call"]["evidence"] == {"n": 30, "lb_r": 0.12}
    assert d["long_call"]["rule_text"] == "R6 promote" and d["long_call"]["decided_by"] == "rule"
    assert d["iron_condor"]["decided_by"] == "owner" and d["iron_condor"]["evidence"] == {"ids": ["s1"]}
    assert {k: v["stage"] for k, v in d.items()} == led.family_stages()
    store.close()
