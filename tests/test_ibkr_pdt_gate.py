"""The live Stage 2 PDT gate (lead PDT rulings P1-P5, 29 Dec 2026). Synthetic only."""

from __future__ import annotations

import itertools
from datetime import date, datetime, timezone

import pytest

from stock_agent.ibkr import pdt_gate as g
from stock_agent.ibkr import stage2_risk
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.pdt_waiver import Waiver

# 2027-03-01 is a Monday; no holiday that week or the one before
MON, TUE, WED, THU, FRI = (date(2027, 3, d) for d in (1, 2, 3, 4, 5))
PREV_THU, PREV_FRI = date(2027, 2, 25), date(2027, 2, 26)
UTC = timezone.utc


def _db(tmp_path):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    stage2_risk.ensure(s._db)
    return s


def _waiver(reconfirm):
    return Waiver(datetime(2027, 2, 1, tzinfo=UTC), reconfirm, "ab" * 32)


def _act(day, sym, side, order, hour=15):
    return {"asset_class": "us_equity", "side": side, "symbol": sym, "order_id": order,
            "transaction_time": datetime(day.year, day.month, day.day, hour, tzinfo=UTC).isoformat()}


def test_window_is_the_five_nyse_sessions_ending_today_and_close_honours_early_closes():
    assert g.window(FRI) == [MON, TUE, WED, THU, FRI]
    assert g.window(WED) == [PREV_THU, PREV_FRI, MON, TUE, WED]
    assert g.close_utc(MON) == datetime(2027, 3, 1, 21, 0, tzinfo=UTC)              # 16:00 EST
    assert g.close_utc(date(2027, 11, 26)) == datetime(2027, 11, 26, 18, 0, tzinfo=UTC)   # 13:00 early close
    with pytest.raises(ValueError):
        g.window(date(2027, 3, 6))                                                   # a Saturday
    with pytest.raises(ValueError):
        g.close_utc(date(2027, 3, 6))


def test_exposure_counts_unmatched_buy_orders_and_outstanding_buys_per_symbol():
    acts = [_act(WED, "AAA", "buy", "1"), _act(WED, "AAA", "sell", "2"),     # a completed day trade
            _act(WED, "BBB", "buy", "3"),                                     # open
            _act(TUE, "CCC", "buy", "4"),                                     # another day
            {**_act(WED, "DDD", "buy", "5"), "asset_class": "us_option"}]
    assert g.exposure(acts, WED, []) == 1
    assert g.exposure(acts, WED, [("w1", "AAA")]) == 2                        # a second AAA buy order
    assert g.exposure(acts, WED, [("w2", "EEE"), ("lost", "?lost")]) == 3     # an intent with no symbol counts


def test_journal_coverage_a_after_close_and_b_quiet_with_no_later_send(tmp_path):
    s = _db(tmp_path)
    try:
        db = s._db
        assert not g.journal_covered(db, MON)
        s.stamp_exec_coverage(MON, at=datetime(2027, 3, 1, 20, 0, tzinfo=UTC), after_close=False,
                              working=1, exposure=0, send_seq=s.send_high_water())
        assert not g.journal_covered(db, MON)                                 # before close, a working order
        s.stamp_exec_coverage(MON, at=datetime(2027, 3, 1, 21, 5, tzinfo=UTC), after_close=True,
                              working=3, exposure=1, send_seq=s.send_high_water())
        assert g.journal_covered(db, MON)                                     # (a)
        s.stamp_exec_coverage(TUE, at=datetime(2027, 3, 2, 18, 0, tzinfo=UTC), after_close=False,
                              working=0, exposure=0, send_seq=s.send_high_water())
        assert g.journal_covered(db, TUE)                                     # (b)
        s.record_send("sa-g-1", client_id=7, submitted_at=datetime(2027, 3, 2, 19, 0, tzinfo=UTC))
        assert not g.journal_covered(db, TUE)                                 # a bot send after it that day
        s.stamp_exec_coverage(WED, at=datetime(2027, 3, 3, 18, 0, tzinfo=UTC), after_close=False,
                              working=0, exposure=0, send_seq=s.send_high_water())
        s.record_send("sa-g-2", client_id=7, submitted_at=datetime(2027, 3, 4, 15, 0, tzinfo=UTC))
        assert g.journal_covered(db, WED)                                     # a send on a later date only
        s.stamp_exec_coverage(THU, at=datetime(2027, 3, 4, 21, 5, tzinfo=UTC), after_close=False,
                              working=0, exposure=1, send_seq=s.send_high_water())
        assert not g.journal_covered(db, THU)                                 # open exposure at the stamp
        # a stamp whose time is not on the New York date of its session never covers it
        s.stamp_exec_coverage(FRI, at=datetime(2027, 3, 6, 6, 0, tzinfo=UTC), after_close=True,
                              working=0, exposure=0, send_seq=s.send_high_water())
        assert not g.journal_covered(db, FRI)
    finally:
        s._db.close()


def test_uncovered_sessions_use_the_waiver_only_for_sessions_closed_before_its_reconfirm(tmp_path):
    s = _db(tmp_path)
    try:
        db = s._db
        assert g.uncovered(db, FRI, None) == [MON, TUE, WED, THU]
        w = _waiver(datetime(2027, 3, 3, 21, 0, tzinfo=UTC))                 # exactly Wednesday's close
        assert g.uncovered(db, FRI, w) == [THU]
        s.stamp_exec_coverage(THU, at=datetime(2027, 3, 4, 21, 1, tzinfo=UTC), after_close=True,
                              working=1, exposure=0, send_seq=s.send_high_water())
        assert g.uncovered(db, FRI, w) == []
        assert g.uncovered(db, FRI, _waiver(datetime(2027, 3, 3, 20, 59, tzinfo=UTC))) == [WED]
    finally:
        s._db.close()


def _covered_all(s, days):
    for d in days:
        s.stamp_exec_coverage(d, at=g.close_utc(d), after_close=True, working=0, exposure=0, send_seq=s.send_high_water())


def test_check_refuses_each_condition_and_admits_when_all_hold(tmp_path):
    s = _db(tmp_path)
    try:
        db = s._db
        ok = g.PdtInputs(0, 0)
        assert g.check(db, FRI, None) == "PDT evidence is unknown for this send"
        assert g.check(db, FRI, ok).startswith("PDT: 4 earlier session(s) in the window have no execution coverage")
        _covered_all(s, [MON, TUE, WED, THU])
        assert g.check(db, FRI, ok) is None
        assert g.check(db, FRI, g.PdtInputs(1, 0)) is None
        for n, x in ((2, 0), (1, 1), (0, 2), (3, 0)):
            assert g.check(db, FRI, g.PdtInputs(n, x)).startswith("PDT: "), (n, x)
        for bad in (g.PdtInputs(None, 0), g.PdtInputs(0, None), g.PdtInputs(-1, 0), g.PdtInputs(True, 0)):
            assert g.check(db, FRI, bad) == "the day-trade count or today's open round-trip exposure is unknown"
        db.execute("INSERT INTO s2_res (ref, symbol, con_id, qty, cost, ny_day, at, status, released_at)"
                   " VALUES ('sa-r1','AAA',1,'1','10',?, ?, 'cancelled', ?)",
                   (FRI.isoformat(), "2027-03-05T15:00:00+00:00", "2027-03-05T15:01:00+00:00"))
        assert g.check(db, FRI, ok) == "one Stage 2 entry per New York session: this session's is already used"
        _covered_all(s, [PREV_THU, PREV_FRI])
        assert g.check(db, THU, ok) is None                                   # another day's row does not count
    finally:
        s._db.close()


def test_the_waiver_reason_is_named_when_it_is_the_missing_cover(tmp_path):
    s = _db(tmp_path)
    try:
        why = g.check(s._db, FRI, g.PdtInputs(0, 0, None, "IBKR_PDT_WAIVER_ANSWER is absent or blank"))
        assert why.startswith("PDT: 4 earlier session(s)") and "IBKR_PDT_WAIVER_ANSWER is absent" in why
        assert g.check(s._db, FRI, g.PdtInputs(0, 0, _waiver(datetime(2027, 3, 4, 22, tzinfo=UTC)))) is None
    finally:
        s._db.close()


def test_worst_case_bound_no_five_session_window_holds_four_day_trades():
    """Lead D/P4: refuse at >= 2 (completed in the window + open today), one Stage 2 admission
    per session (one buy order: at most one day trade), plus the one epoch probe at any time
    in any session. Enumerated exhaustively over 8 sessions: never more than 3 in a window."""
    sessions = 8
    worst = 0
    for probe_day in range(sessions):
        for probe_when in ("before-complete", "before-open", "after", "never-trades"):
            for trades in itertools.product((False, True), repeat=sessions):
                per_day = [0] * sessions
                for d in range(sessions):
                    completed = sum(per_day[max(0, d - 4):d + 1])
                    exposure = 0
                    if d == probe_day and probe_when == "before-complete":
                        per_day[d] += 1
                        completed += 1
                    elif d == probe_day and probe_when == "before-open":
                        exposure = 1
                    admitted = completed + exposure < g.LIMIT
                    if admitted and trades[d]:
                        per_day[d] += 1
                    if d == probe_day and probe_when in ("before-open", "after"):
                        per_day[d] += 1
                for d in range(sessions):
                    worst = max(worst, sum(per_day[max(0, d - 4):d + 1]))
    assert worst == 3          # <= 3, and reached (the model is not vacuous)
