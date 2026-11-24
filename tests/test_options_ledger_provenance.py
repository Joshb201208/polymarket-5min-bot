"""R6 terminal-order provenance at the ledger (lead's ruling), through the book path.

Hand-written synthetic shapes.  The engine records each attempt's per-leg fills with
proof ``activity`` (broker FILL activities that reconcile) or ``order_record`` (the
broker's terminal order record as one slice).  The ledger scores both, labels the trade
by the weakest proof, keeps a cancelled partial's executed quantity, and a report-time
retry upgrades the trade once activities arrive.  Only activity trades can PROMOTE;
CUT/PAUSE count both.
"""

from datetime import datetime, timedelta, timezone

import pytest

from stock_agent.options_book import Leg, Structure
from stock_agent.options_ledger_book import LedgerBookStore
from stock_agent.options_reporting import evaluate_family_verdict_r6, render_weekly_options_scorecard
from tests.options_ledger_support import T0, make_store

C = "AAA261218C00100000"
T1 = T0 + timedelta(minutes=30)


def _iso(t):
    return t.isoformat()


def _fill(cid, purpose, qty, price, at, proof, n):
    return {"cid": cid, "purpose": purpose, "contract": C, "qty": qty, "price": price, "at": _iso(at),
            "proof": proof, "slice_id": f"{cid}-{n}"}


def _book(tmp_path):
    store, led = make_store(tmp_path / "s.db")
    return store, led, LedgerBookStore(store, led)


def _open_struct(proof="activity", sid="os-1"):
    st = Structure(id=sid, underlying="AAA", strategy="long_call", direction="bullish", qty=2,
                   expiry="2026-12-18", legs=[Leg(C, "buy", "call", 100.0, "2026-12-18", 1)], state="open",
                   max_loss=1000.0, certified_max_loss=1000.0, opened_at=_iso(T0), entry_debit=5.0,
                   net_open_ps=5.0, open_client_id="o1", quote_grade="realtime", idea_source="scan")
    # the analyst's case: one order fills 1 x $4.00 then 1 x $6.00 with the market at $5.00
    st.leg_fills = [_fill("o1", "open", 1, 4.00, T0, proof, 0),
                    _fill("o1", "open", 1, 6.00, T0 + timedelta(seconds=5), proof, 1)]
    st.order_quotes = {"o1": {C: [5.00, 5.00, _iso(T0)]}}
    st.order_grades = {"o1": "realtime"}
    return st


def _close_in_two_attempts(book, st, second_proof, others=()):
    """c1 sells 1 lot, then is cancelled; c2 sells the remaining lot."""
    def book_save(s):
        book.save([*others, s], {}, {})
    book_save(st)
    st.state, st.close_client_id = "closing", "c1"
    st.order_quotes["c1"] = {C: [5.00, 5.00, _iso(T1)]}
    st.order_grades["c1"] = "realtime"
    st.leg_fills.append(_fill("c1", "close", -1, 5.00, T1, "activity", 0))
    book_save(st)
    t2 = T1 + timedelta(seconds=60)
    st.close_client_id, st.qty, st.partial_qty, st.partial_pnl = "c2", 1, 1, 0.0
    st.order_quotes["c2"] = {C: [5.00, 5.00, _iso(t2)]}
    st.order_grades["c2"] = "realtime"
    book_save(st)
    st.leg_fills.append(_fill("c2", "close", -1, 5.00, t2, second_proof, 0))
    st.state, st.exit_credit, st.realized_pnl, st.closed_at = "closed", 5.00, 0.0, _iso(t2)
    book_save(st)


def test_cancelled_partial_close_keeps_its_quantity_and_the_trade_scores(tmp_path):
    store, led, book = _book(tmp_path)
    st = _open_struct()
    _close_in_two_attempts(book, st, "activity")
    orders = {o["client_order_id"]: o for o in led.orders("os-1")}
    assert orders["c1"]["status"] == "canceled" and orders["c1"]["filled_qty"] == 1
    assert orders["c2"]["filled_qty"] == 1 and orders["o1"]["filled_qty"] == 2
    s = led.get("os-1")
    assert s["pnl_live_equiv_usd"] == pytest.approx(-102.60), s["live_equiv_reason"]
    (row,) = led.closed()
    assert row["fill_provenance"] == "activity"
    store.close()


def test_cancelled_partial_quantity_is_durable_without_proof(tmp_path):
    store, led, book = _book(tmp_path)
    st = _open_struct()
    _close_in_two_attempts(book, st, "unproved")
    assert {o["client_order_id"]: o["filled_qty"] for o in led.orders("os-1")}["c1"] == 1
    st.leg_fills = [f for f in st.leg_fills if f["cid"] != "c1"]  # a later book drops the record
    book.save([st], {}, {})
    assert {o["client_order_id"]: o["filled_qty"] for o in led.orders("os-1")}["c1"] == 1
    assert led.get("os-1")["pnl_live_equiv_usd"] is None and led.closed()[0]["fill_provenance"] is None
    store.close()


def _open_struct_order_record():
    """The open proved only by the broker's terminal order record: one averaged slice."""
    st = _open_struct()
    st.leg_fills = [_fill("o1", "open", 2, 5.00, T0, "order_record", "rec")]
    return st


def _fills_at(store, cid):
    return sorted((r["qty"], r["price"], r["at"], r["source"]) for r in store.conn.execute(
        "SELECT qty, price, at, source FROM opt_fills WHERE client_order_id=?", (cid,)))


def test_retry_replacing_an_averaged_fallback_with_two_activity_slices_rescores_in_the_sync(tmp_path):
    store, led, book = _book(tmp_path)
    st = _open_struct_order_record()
    _close_in_two_attempts(book, st, "activity")
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-2.60)  # 2 x $5 at a $5 market: fees only
    assert led.closed()[0]["fill_provenance"] == "order_record"
    # the engine's retry reconciles the FILL activities: 1 x $4.00 then 1 x $6.00 (same $5 average)
    acts = [_fill("o1", "open", 1, 4.00, T0, "activity", 0),
            _fill("o1", "open", 1, 6.00, T0 + timedelta(seconds=5), "activity", 1)]
    st.leg_fills = acts + [f for f in st.leg_fills if f["cid"] != "o1"]
    book.save([st], {}, {})
    # the same transaction re-scored: J clamps the $4 buy and keeps the $6 one
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-102.60)
    assert led.closed()[0]["fill_provenance"] == "activity"
    assert _fills_at(store, "o1") == [(1, 4.0, _iso(T0), "book_activity"),
                                      (1, 6.0, _iso(T0 + timedelta(seconds=5)), "book_activity")]
    assert led.rescore_unscorable() == [] and led.rescore_unscorable() == []
    book.save([st], {}, {})
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-102.60)
    assert _fills_at(store, "o1")[0][2] == _iso(T0)  # raw broker times untouched
    store.close()


def test_retry_with_a_different_activity_price_is_not_left_on_the_fallback_score(tmp_path):
    """K's reproduction: c2's fallback said $5, its FILL activity says $3."""
    store, led, book = _book(tmp_path)
    st = _open_struct()
    _close_in_two_attempts(book, st, "order_record")
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-102.60)
    st.leg_fills[-1] = {**st.leg_fills[-1], "proof": "activity", "price": 3.00, "slice_id": "c2-act"}
    book.save([st], {}, {})
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-302.60)
    assert led.closed()[0]["fill_provenance"] == "activity"
    assert led.rescore_unscorable() == []
    store.close()


def test_retry_makes_an_unscorable_trade_scorable(tmp_path):
    store, led, book = _book(tmp_path)
    st = _open_struct(proof="unproved")
    _close_in_two_attempts(book, st, "activity")
    assert led.get("os-1")["pnl_live_equiv_usd"] is None
    for f in st.leg_fills:
        f["proof"] = "activity"
    book.save([st], {}, {})
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-102.60)  # re-scored by the sync
    assert led.rescore_unscorable() == []
    store.close()


def test_certified_loss_breaches_lists_only_proved_non_adopted_rows(tmp_path):
    store, led, book = _book(tmp_path)
    proved = _open_struct()
    proved.max_loss = proved.certified_max_loss = 50.0  # a -$100 raw loss is 2x the certified loss
    _close_in_two_attempts(book, proved, "activity")
    other = Structure(**{**_open_struct(sid="os-2").__dict__})
    other.open_client_id = "o9"
    other.leg_fills = [{**f, "cid": "o9", "proof": "unproved", "slice_id": f"o9-{i}"}
                       for i, f in enumerate(other.leg_fills)]
    other.order_quotes, other.order_grades = {"o9": other.order_quotes["o1"]}, {"o9": "realtime"}
    other.max_loss = other.certified_max_loss = 50.0
    other.state, other.exit_credit, other.realized_pnl, other.closed_at = "closed", 5.0, 0.0, _iso(T1)
    book.save([proved, other], {}, {})
    store.conn.execute("UPDATE opt_structures SET realised_usd=-100.0")  # both lost 2x the certified loss
    (b,) = led.certified_loss_breaches()
    assert b == {"family": led.get("os-1")["family"], "structure_id": "os-1", "certified_max_loss_usd": 50.0,
                 "realised_usd": -100.0, "fill_provenance": "activity", "closed_at": led.get("os-1")["closed_at"]}
    store.conn.execute("UPDATE opt_structures SET idea_source='legacy_adopted' WHERE structure_id='os-1'")
    assert led.certified_loss_breaches() == []
    store.close()


# ------------------------------------------------------------- scorecard policy
def _rows(n, prov, pnl, start=0):
    base = datetime(2026, 9, 1, 14, 30, tzinfo=timezone.utc)
    return [{"structure_id": f"{prov}-{i}", "family": "put_credit_spread", "idea_source": "scan",
             "max_loss_usd": 400.0, "realised_usd": pnl, "pnl_live_equiv_usd": pnl,
             "fill_provenance": prov,
             "opened_at": (base + timedelta(days=2 * (i + start))).isoformat(),
             "closed_at": (base + timedelta(days=2 * (i + start), hours=5)).isoformat()} for i in range(n)]


def _strong(n, prov, start=0):
    rows = _rows(n, prov, 180.0, start)
    for i, r in enumerate(rows):
        if i % 2:
            r["realised_usd"] = r["pnl_live_equiv_usd"] = -40.0
    return rows


def test_order_record_trades_cannot_promote_even_with_some_activity_trades():
    rows = _strong(32, "order_record") + _strong(4, "activity", start=40)
    v = evaluate_family_verdict_r6("put_credit_spread", rows, quote_grade="realtime",
                                   as_of=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert v.verdict == "HOLD" and v.order_record_trades == 32 and v.activity_trades == 4
    promo = evaluate_family_verdict_r6("put_credit_spread", _strong(32, "activity"), quote_grade="realtime",
                                       as_of=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert promo.verdict == "PROMOTE"


def test_order_record_losses_still_cut_and_pause():
    v = evaluate_family_verdict_r6("put_credit_spread", _rows(8, "order_record", -300.0))
    assert v.verdict == "PAUSE"
    v = evaluate_family_verdict_r6("put_credit_spread", _rows(15, "order_record", -60.0))
    assert v.verdict in ("CUT", "PAUSE") and v.order_record_trades == 15


def test_card_shows_the_provenance_buckets_and_unscorable_count():
    rows = _rows(2, "activity", 50.0) + _rows(3, "order_record", 50.0, start=5)
    rows.append({**_rows(1, None, 0.0, start=9)[0], "structure_id": "u-1", "pnl_live_equiv_usd": None})
    embeds, payload = render_weekly_options_scorecard(as_of_date=datetime(2026, 10, 1).date(), closed_rows=rows)
    text = str(embeds)
    assert "2 broker activity" in text and "3 order record" in text and "1 unscorable" in text


def test_report_retry_rescores_evidence_written_outside_the_book_sync(tmp_path):
    store, led, book = _book(tmp_path)
    _close_in_two_attempts(book, _open_struct(), "activity")
    store.conn.execute("UPDATE opt_fills SET price=3.0 WHERE client_order_id='c2'")  # a direct broker event
    assert led.rescore_unscorable() == ["os-1"]
    assert led.get("os-1")["pnl_live_equiv_usd"] == pytest.approx(-302.60)
    assert led.rescore_unscorable() == []
    store.close()


def _hedges(n, prov, benefit_pct, start=0):
    rows = _rows(n, prov, -20.0, start)
    for r in rows:
        r["family"], r["stress_benefit_pct"] = "index_put_hedge", benefit_pct
    return rows


def test_hedge_promotion_is_judged_on_activity_hedges_alone():
    as_of = datetime(2027, 3, 1, tzinfo=timezone.utc)
    rows = _hedges(30, "activity", 0.01) + _hedges(28, "order_record", 0.25, start=40)
    v = evaluate_family_verdict_r6("index_put_hedge", rows, quote_grade="realtime", as_of=as_of)
    assert v.verdict != "PROMOTE"
    v = evaluate_family_verdict_r6("index_put_hedge", _hedges(30, "activity", 0.25), quote_grade="realtime",
                                   as_of=as_of)
    assert v.verdict == "PROMOTE"


def test_rows_without_fill_proof_are_unscorable_for_every_route():
    v = evaluate_family_verdict_r6("put_credit_spread", _rows(15, None, -60.0))
    assert v.verdict == "HOLD" and v.scorable_trades == 0 and len(v.unscorable_structure_ids) == 15
    unproved = {**_rows(1, None, -500.0)[0], "pnl_live_equiv_usd": None}
    v = evaluate_family_verdict_r6("put_credit_spread", [unproved])
    assert v.verdict == "HOLD" and not v.max_loss_breach  # an unproved raw number is no bug proof
    proved = {**unproved, "fill_provenance": "order_record"}  # proved fills, missing quote
    v = evaluate_family_verdict_r6("put_credit_spread", [proved])
    assert v.verdict == "PAUSE" and v.max_loss_breach
    assert (v.activity_trades, v.order_record_trades, v.unscorable_structure_ids) == (0, 0, (proved["structure_id"],))


def test_hedge_promotion_span_is_dated_from_the_hedges_with_a_benefit_measurement():
    nov = datetime(2026, 11, 1, 14, 30, tzinfo=timezone.utc)
    early = {**_hedges(1, "activity", 0.15)[0], "structure_id": "early", "stress_benefit_pct": None}
    rows = [early] + [{**r, "closed_at": (nov + timedelta(hours=8 * i)).isoformat(),
                       "opened_at": (nov + timedelta(hours=8 * i - 1)).isoformat()}
                      for i, r in enumerate(_hedges(30, "activity", 0.15))]
    v = evaluate_family_verdict_r6("index_put_hedge", rows, quote_grade="realtime",
                                   as_of=datetime(2026, 11, 11, tzinfo=timezone.utc))
    assert v.verdict != "PROMOTE"  # ten days of measured hedges, not the Sep 1 one


def test_buckets_and_unscorable_add_up_to_closed():
    bad = {**_rows(1, "activity", 50.0)[0], "max_loss_usd": 0.0}
    v = evaluate_family_verdict_r6("put_credit_spread", [bad])
    assert (v.activity_trades, v.order_record_trades, len(v.unscorable_structure_ids), v.closed_trades) == (0, 0, 1, 1)
