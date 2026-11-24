"""R6: every proved fill slice is scored on its own; one unproved slice makes the trade unscorable.

strategy_analyst's reproduction (harness reference ebec2a7): one open order fills
1 x $4.00 then 1 x $6.00 with the market at $5.00, then closes 2 x $5.00.  J's model
clamps the $4 buy to the market and keeps the $6 buy, so the trade is -$100 - $2.60
fees.  Averaging the order to 2 x $5 first hid the slippage (-$2.60).
"""

from datetime import timedelta

import pytest

from stock_agent.options_ledger import FillEvidence, OptionsLedger
from stock_agent.options_reporting import evaluate_family_verdict_r6
from stock_agent.options_ledger_book import LedgerBookStore
from tests.options_ledger_support import T0, make_store, spec_for

T1 = T0 + timedelta(minutes=30)


@pytest.fixture
def led(tmp_path):
    store, ledger = make_store(tmp_path / "state.db")
    yield ledger
    store.close()


def _fill(cid, contract, qty, price, at, n):
    return FillEvidence(f"{cid}-{n}", cid, contract, qty, price, at)


def _open(led, family, qty):
    spec, order, sig = spec_for(family, qty)
    spec = spec.__class__(**{**spec.__dict__, "max_loss_usd": 1000.0})
    sid = led.open_structure(spec, order._replace(quote_grade="realtime") if hasattr(order, "_replace")
                             else order.__class__(**{**order.__dict__, "quote_grade": "realtime"}), sig)
    return sid, [lg.contract for lg in spec.legs], led.orders(sid)[0]["client_order_id"]


def _close(led, sid, fills, quotes, avg):
    cid = led.prepare_order(sid, "close", avg, {}, quote_grade="realtime")
    for n, (sym, q, px, at) in enumerate(fills):
        led.record_fill(_fill(cid, sym, q, px, at, n))
    led.order_terminal(cid, "filled", sum(abs(f[1]) for f in fills if f[0] == fills[0][0]), avg, [],
                       leg_quotes=quotes)
    return cid


def test_analyst_reproduction_same_order_two_slices(led):
    sid, (c,), ocid = _open(led, "long_call", 2)
    led.record_fill(_fill(ocid, c, 1, 4.00, T0, 0))
    led.record_fill(_fill(ocid, c, 1, 6.00, T0 + timedelta(seconds=5), 1))
    led.order_terminal(ocid, "filled", 2, 5.00, [], leg_quotes={c: (5.00, 5.00, T0)})
    _close(led, sid, [(c, -2, 5.00, T1)], {c: (5.00, 5.00, T1)}, -5.00)
    s = led.get(sid)
    assert s["state"] == "closed" and s["realised_usd"] == pytest.approx(0.0)
    assert s["pnl_live_equiv_usd"] == pytest.approx(-102.60), s["live_equiv_reason"]
    assert s["live_equiv_reason"] is None and s["fees_usd"] == pytest.approx(2.60)


def test_slice_without_broker_time_makes_the_trade_unscorable(led):
    sid, (c,), ocid = _open(led, "long_call", 2)
    led.record_fill(_fill(ocid, c, 1, 4.00, T0, 0))
    led.record_fill(_fill(ocid, c, 1, 6.00, T0 + timedelta(seconds=5), 1))
    led.store.conn.execute("UPDATE opt_fills SET at='' WHERE evidence_id=?", (f"{ocid}-1",))  # broker gave no time
    led.order_terminal(ocid, "filled", 2, 5.00, [], leg_quotes={c: (5.00, 5.00, T0)})
    _close(led, sid, [(c, -2, 5.00, T1)], {c: (5.00, 5.00, T1)}, -5.00)
    s = led.get(sid)
    assert s["pnl_live_equiv_usd"] is None and s["pnl_live_equiv_stress_usd"] is None
    assert "no broker time" in s["live_equiv_reason"]


def test_book_sync_fill_with_no_time_is_unscorable(tmp_path):
    """The manager path: a carried leg fill whose broker 'at' is missing is stored as 'None'."""
    store, led = make_store(tmp_path / "s.db")
    sid, (c,), ocid = _open(led, "long_call", 1)
    store.conn.execute("INSERT INTO opt_fills(evidence_id, structure_id, client_order_id, contract, qty, price, at,"
                       " source) VALUES ('e1', ?, ?, ?, 1, 4.0, 'None', 'book_order_complete')", (sid, ocid, c))
    led.order_terminal(ocid, "filled", 1, 4.00, [], leg_quotes={c: (3.95, 4.05, T0)})
    _close(led, sid, [(c, -1, 5.00, T1)], {c: (4.95, 5.05, T1)}, -5.00)
    assert "no broker time" in led.get(sid)["live_equiv_reason"]
    assert led.get(sid)["pnl_live_equiv_usd"] is None


def test_slice_past_the_quote_window_is_unscorable(led):
    sid, (c,), ocid = _open(led, "long_call", 2)
    led.record_fill(_fill(ocid, c, 1, 4.00, T0, 0))
    led.record_fill(_fill(ocid, c, 1, 6.00, T0 + timedelta(seconds=121), 1))  # no quote within 120 s
    led.order_terminal(ocid, "filled", 2, 5.00, [], leg_quotes={c: (5.00, 5.00, T0)})
    _close(led, sid, [(c, -2, 5.00, T1)], {c: (5.00, 5.00, T1)}, -5.00)
    s = led.get(sid)
    assert s["pnl_live_equiv_usd"] is None and "stale" in s["live_equiv_reason"]


def test_lot_ratio_not_provable_is_unscorable(led):
    sid, (c100, c105), ocid = _open(led, "call_debit_spread", 2)
    q = {c100: (2.95, 3.05, T0), c105: (0.95, 1.05, T0)}
    # long leg 2 at once, short leg 1 + 1: the slices cannot be paired into units
    led.record_fill(_fill(ocid, c100, 2, 3.00, T0, 0))
    led.record_fill(_fill(ocid, c105, -1, 1.00, T0, 1))
    led.record_fill(_fill(ocid, c105, -1, 1.00, T0 + timedelta(seconds=2), 2))
    led.order_terminal(ocid, "filled", 2, 2.00, [], leg_quotes=q)
    qc = {c100: (2.95, 3.05, T1), c105: (0.95, 1.05, T1)}
    _close(led, sid, [(c100, -2, 3.00, T1), (c105, 2, 1.00, T1)], qc, -2.00)
    s = led.get(sid)
    assert s["pnl_live_equiv_usd"] is None
    assert "pair" in s["live_equiv_reason"], s["live_equiv_reason"]


def test_multi_leg_slices_scored_per_slice(led):
    sid, (c100, c105), ocid = _open(led, "call_debit_spread", 2)
    q = {c100: (2.95, 3.05, T0), c105: (0.95, 1.05, T0)}
    for n, (sym, qty, px, dt) in enumerate([(c100, 1, 3.00, 0), (c105, -1, 1.00, 0),
                                            (c100, 1, 3.05, 3), (c105, -1, 0.95, 3)]):
        led.record_fill(_fill(ocid, sym, qty, px, T0 + timedelta(seconds=dt), n))
    led.order_terminal(ocid, "filled", 2, 2.05, [], leg_quotes=q)
    qc = {c100: (2.95, 3.05, T1), c105: (0.95, 1.05, T1)}
    _close(led, sid, [(c100, -2, 3.00, T1), (c105, 2, 1.00, T1)], qc, -2.00)
    s = led.get(sid)
    assert s["live_equiv_reason"] is None and s["pnl_live_equiv_usd"] is not None
    assert s["realised_usd"] == pytest.approx(-10.0)
    assert s["pnl_live_equiv_usd"] < s["realised_usd"]


def test_fills_short_of_filled_qty_are_unscorable(led):
    sid, (c,), ocid = _open(led, "long_call", 2)
    led.record_fill(_fill(ocid, c, 1, 4.00, T0, 0))
    led.order_terminal(ocid, "filled", 2, 4.00, [], leg_quotes={c: (3.95, 4.05, T0)})  # 2 filled, 1 proved
    _close(led, sid, [(c, -2, 5.00, T1)], {c: (4.95, 5.05, T1)}, -5.00)
    assert "prove 1 of 2" in led.get(sid)["live_equiv_reason"]


# ------------------------------------------------------------- R denominator
def test_r_denominator_is_the_certified_max_loss_pinned_at_open(tmp_path):
    from dataclasses import replace

    from stock_agent.options_book import Leg, Structure
    store, led = make_store(tmp_path / "s.db")
    book = LedgerBookStore(store, led)
    leg = [Leg("AAA261218C00100000", "buy", "call", 100.0, "2026-12-18", 1)]
    st = Structure(id="os-1", underlying="AAA", strategy="long_call", direction="bullish", qty=1,
                   expiry="2026-12-18", legs=leg, state="open", max_loss=400.0, certified_max_loss=400.0,
                   opened_at=T0.isoformat())
    book.save([st], {}, {})
    assert led.get("os-1")["max_loss_usd"] == 400.0
    st.max_loss = 900.0  # a live re-mark must not move the R denominator
    book.save([st], {}, {})
    assert led.get("os-1")["max_loss_usd"] == 400.0 and led.get("os-1")["max_loss_open_usd"] == 900.0
    legacy = replace(st, id="os-2", certified_max_loss=None, max_loss=300.0)
    book.save([st, legacy], {}, {})
    legacy.max_loss = 50.0
    book.save([st, legacy], {}, {})
    assert led.get("os-2")["max_loss_usd"] == 300.0  # no certificate: pinned at first open


# ------------------------------------------------------------- scorecard
def test_unscorable_trades_do_not_count_and_are_listed():
    rows = [{"structure_id": f"s{i}", "family": "long_call", "realised_usd": 100.0, "pnl_live_equiv_usd": 80.0,
             "max_loss_usd": 400.0, "closed_at": f"2026-11-{10 + i:02d}T20:00:00+00:00",
             "opened_at": f"2026-11-{10 + i:02d}T15:00:00+00:00", "fill_provenance": "activity"} for i in range(3)]
    rows.append({"structure_id": "sx", "family": "long_call", "realised_usd": 5000.0, "pnl_live_equiv_usd": None,
                 "fill_provenance": "activity", "max_loss_usd": 400.0, "closed_at": "2026-11-20T20:00:00+00:00",
                 "opened_at": "2026-11-20T15:00:00+00:00"})
    card = evaluate_family_verdict_r6("long_call", rows, quote_grade="realtime")
    assert card.unscorable_structure_ids == ("sx",)
    assert card.scorable_trades == 3 and card.pnl_live_equiv_usd == pytest.approx(240.0)
    assert card.expectancy_usd == pytest.approx(80.0) and card.win_rate == pytest.approx(1.0)
    assert card.to_dict()["unscorable_structure_ids"] == ["sx"]
    assert OptionsLedger  # imported for the fixture's types


# ------------------------------------------------------------- provenance (lead ruling)
def _spread_open(led, legs_at, quote_at):
    sid, (c100, c105), ocid = _open(led, "call_debit_spread", 1)
    led.record_fill(_fill(ocid, c100, 1, 3.00, legs_at[0], 0))
    led.record_fill(_fill(ocid, c105, -1, 1.00, legs_at[1], 1))
    led.order_terminal(ocid, "filled", 1, 2.00, [],
                       leg_quotes={c100: (2.95, 3.05, quote_at[0]), c105: (0.95, 1.05, quote_at[1])})
    qc = {c100: (2.95, 3.05, T1), c105: (0.95, 1.05, T1)}
    _close(led, sid, [(c100, -1, 3.00, T1), (c105, 1, 1.00, T1)], qc, -2.00)
    return led.get(sid)


def test_k_case_legs_60s_apart_with_mid_quotes_is_null(led):
    """K: leg A at T0, leg B at T0+60s, both quotes at T0+30s.  A's quote is after A's own
    fill and the legs are not proved to pair: NULL, not -$7.60."""
    s = _spread_open(led, (T0, T0 + timedelta(seconds=60)), (T0 + timedelta(seconds=30),) * 2)
    assert s["pnl_live_equiv_usd"] is None and s["live_equiv_reason"]


def test_one_second_skew_with_a_future_quote_on_the_earlier_leg_is_null(led):
    """Analyst pin: legs pair (1s apart) but leg A's quote is stamped after A's own fill
    (though before B's): rejected per leg, so the 2s window cannot mask the quote clock."""
    s = _spread_open(led, (T0, T0 + timedelta(seconds=1)), (T0 + timedelta(milliseconds=500), T0))
    assert s["pnl_live_equiv_usd"] is None and "after its own fill" in s["live_equiv_reason"]


def test_legs_paired_within_window_with_own_valid_quotes_score(led):
    s = _spread_open(led, (T0, T0 + timedelta(seconds=2)), (T0 - timedelta(seconds=5), T0 - timedelta(seconds=5)))
    assert s["live_equiv_reason"] is None and s["pnl_live_equiv_usd"] is not None
    s3 = _spread_open(led, (T0, T0 + timedelta(seconds=3)), (T0 - timedelta(seconds=5),) * 2)
    assert s3["pnl_live_equiv_usd"] is None and "not proved to pair" in s3["live_equiv_reason"]


def test_later_leg_quote_between_the_two_fills_is_timely_and_scores(led):
    """Analyst pin: A fills at T0, B at T0+2s; B's quote at T0+1s is before B's own fill,
    so it is valid even though it is after A's.  Must score, and equal the same trade
    with both quotes before T0 (the quote's bid/ask, not its stamp, sets the price)."""
    s = _spread_open(led, (T0, T0 + timedelta(seconds=2)), (T0 - timedelta(seconds=1), T0 + timedelta(seconds=1)))
    assert s["live_equiv_reason"] is None, s["live_equiv_reason"]
    ref = _spread_open(led, (T0, T0 + timedelta(seconds=2)), (T0 - timedelta(seconds=1),) * 2)
    assert s["pnl_live_equiv_usd"] == pytest.approx(ref["pnl_live_equiv_usd"])


def test_each_leg_quote_is_aged_against_its_own_fill(led):
    # B fills 2s after A; B's quote is 119s before A (121s before B's own fill): stale for B
    s = _spread_open(led, (T0, T0 + timedelta(seconds=2)), (T0 - timedelta(seconds=5), T0 - timedelta(seconds=119)))
    assert s["pnl_live_equiv_usd"] is None and "stale" in s["live_equiv_reason"]


@pytest.mark.parametrize("source", ["book_unproved", "book_sync"])
def test_unproved_or_delta_derived_book_evidence_is_null(tmp_path, source):
    store, led = make_store(tmp_path / "s.db")
    sid, (c,), ocid = _open(led, "long_call", 1)
    store.conn.execute("INSERT INTO opt_fills(evidence_id, structure_id, client_order_id, contract, qty, price, at,"
                       " source) VALUES ('e1', ?, ?, ?, 1, 4.0, ?, ?)", (sid, ocid, c, T0.isoformat(), source))
    led.order_terminal(ocid, "filled", 1, 4.00, [], leg_quotes={c: (3.95, 4.05, T0)})
    _close(led, sid, [(c, -1, 5.00, T1)], {c: (4.95, 5.05, T1)}, -5.00)
    s = led.get(sid)
    assert s["pnl_live_equiv_usd"] is None and "not proved by the broker" in s["live_equiv_reason"]
    store.close()


def test_order_complete_and_activity_evidence_score(tmp_path):
    store, led = make_store(tmp_path / "s.db")
    sid, (c,), ocid = _open(led, "long_call", 2)
    for n, (src, px, dt) in enumerate([("book_activity", 4.00, 0), ("book_activity", 6.00, 5)]):
        store.conn.execute("INSERT INTO opt_fills(evidence_id, structure_id, client_order_id, contract, qty, price,"
                           " at, source) VALUES (?,?,?,?,1,?,?,?)",
                           (f"a{n}", sid, ocid, c, px, (T0 + timedelta(seconds=dt)).isoformat(), src))
    led.order_terminal(ocid, "filled", 2, 5.00, [], leg_quotes={c: (5.00, 5.00, T0)})
    cid = led.prepare_order(sid, "close", -5.0, {}, quote_grade="realtime")
    store.conn.execute("INSERT INTO opt_fills(evidence_id, structure_id, client_order_id, contract, qty, price, at,"
                       " source) VALUES ('oc', ?, ?, ?, -2, 5.0, ?, 'book_order_complete')", (sid, cid, c, T1.isoformat()))
    led.order_terminal(cid, "filled", 2, -5.00, [], leg_quotes={c: (5.00, 5.00, T1)})
    assert led.get(sid)["pnl_live_equiv_usd"] == pytest.approx(-102.60)  # the analyst's case via activities
    store.close()
