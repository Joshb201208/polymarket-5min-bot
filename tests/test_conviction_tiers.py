"""Release 15 conviction tiers: a conviction-6 starter, config-driven floors, starter caps."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.config import Config, SettingsError, conviction_label, is_starter, load_settings
from stock_agent.ledger import IntentStatus, NewIntent, NewStockEntryRefused
from stock_agent.options_policy import Direction as OptDirection
from stock_agent.options_policy import Proposal, Rejection, Strategy, build_proposal
from stock_agent.options_settings import OptionsSettings, load_options_settings
from stock_agent.reporting import ReportBuilder
from stock_agent.research_gate import ResearchGate
from stock_agent.risk_manager import RiskControls, RiskManager, StarterBook, TradeKind
from tests.exec_helpers import enqueue, make_engine
from tests.ledger_helpers import make_ledger
from tests.test_options_policy import NOW as OPT_NOW
from tests.test_options_policy import TODAY, chain, td
from tests.test_risk_projection import NOW, buy, option, snapshot, stock

D = Decimal


@pytest.fixture
def risk():
    return RiskManager(Config(MARGIN_ENABLED=False))


# ------------------------------------------------------------------ config
def test_defaults_are_the_release_15_floors():
    s = load_settings({})
    assert s.MIN_CONVICTION == 6 and s.CONVICTION_FULL_SIZE_MIN == 7
    assert s.CONVICTION_SIZE_MAP == {6: 0.03, 7: 0.05, 8: 0.07, 9: 0.08, 10: 0.10}
    assert s.CONVICTION_RISK_OFF_STEP == 1 and s.MIN_CONVICTION_EVENT == 7
    assert s.OPTIONS_MIN_EFFECTIVE_CONVICTION == 7 and s.OPTIONS_MIN_RAW_CONVICTION == 7
    assert s.OPTIONS_SINGLE_MIN_CONVICTION == 9 and s.OPTIONS_SINGLE_FALLBACK_MIN_CONVICTION == 8
    assert s.OWNER_MIN_CONVICTION == 7 and s.OWNER_OPTION_MIN_CONVICTION == 8
    assert s.STARTER_MAX_PER_SESSION == 2 and s.STARTER_MAX_EXPOSURE_PCT == 0.09


def test_every_grade_from_the_floor_needs_a_size_tier():
    with pytest.raises(SettingsError, match="CONVICTION_SIZE_MAP"):
        load_settings({"MIN_CONVICTION": "5"})
    with pytest.raises(SettingsError, match="CONVICTION_FULL_SIZE_MIN"):
        load_settings({"MIN_CONVICTION": "8"})
    assert load_settings({"MIN_CONVICTION": "7"}).MIN_CONVICTION == 7  # an env override can raise it


def test_starter_label():
    assert is_starter(6, Config) and not is_starter(7, Config) and not is_starter(5, Config)
    assert conviction_label(6, Config) == "starter (conviction 6)"
    assert conviction_label(8, Config) == "conviction 8/10"


def test_options_settings_read_the_config_floors():
    s = load_options_settings(Config, {})
    assert (s.min_effective_conviction, s.min_raw_conviction, s.single_option_min_conviction,
            s.single_fallback_min_conviction, s.owner_min_effective_conviction) == (7, 7, 9, 8, 8)
    custom = SimpleNamespace(OPTIONS_MIN_EFFECTIVE_CONVICTION=8, OPTIONS_SINGLE_MIN_CONVICTION=10)
    s = load_options_settings(custom, {})
    assert s.min_effective_conviction == 8 and s.single_option_min_conviction == 10


# ---------------------------------------------------------- stock risk gate
def starters(*symbols, commitments=(), **staged):
    return RiskControls(starter_book=StarterBook(
        tuple((s, "open", 6) for s in symbols) + tuple(commitments), staged))


def test_conviction_six_is_sized_at_three_percent(risk):
    six = buy(qty="1", raw_conviction=6, effective_conviction=6)
    assert risk.propose_equity_qty(snapshot(), six, now=NOW, controls=starters()) == 30  # 3% of 100,000 at 100
    assert risk.evaluate_trade(snapshot(), replace(six, qty=D(30)), controls=starters()).ok
    assert risk.evaluate_trade(snapshot(), replace(six, qty=D(31)), controls=starters()).reasons == ("sizing_limit",)
    seven = buy(qty="1", raw_conviction=7, effective_conviction=7)
    assert risk.propose_equity_qty(snapshot(), seven, now=NOW) == 50  # 7-10 unchanged


def test_conviction_five_is_still_refused(risk):
    five = buy(raw_conviction=5, effective_conviction=5)
    assert "conviction_floor" in risk.evaluate_trade(snapshot(), five, controls=starters()).reasons
    assert risk.propose_equity_qty(snapshot(), five, now=NOW, controls=starters()) == 0
    mixed = buy(raw_conviction=5, effective_conviction=6)
    assert "conviction_floor" in risk.evaluate_trade(snapshot(), mixed, controls=starters()).reasons


def test_a_starter_under_one_share_is_skipped_on_a_small_account(risk):
    # US$10,000 equity: 3% is US$300, so a US$600 stock sizes to zero whole shares
    book = snapshot(cash="10000", equity="10000")
    six = buy(qty="1", price=D(600), analysis_price=D(600), raw_conviction=6, effective_conviction=6)
    assert risk.propose_equity_qty(book, six, now=NOW, controls=starters()) == 0
    assert risk.evaluate_trade(book, six, controls=starters()).reasons == ("sizing_limit",)


def test_starter_exposure_cap_counts_open_and_staged_starters(risk):
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    assert risk.evaluate_trade(book, six, controls=starters("BBB", "CCC")).ok  # 3 + 3 + 3 = 9%
    staged = starters("BBB", "CCC", DDD=6)
    assert risk.evaluate_trade(book, six, controls=staged).reasons == ("starter_exposure_cap",)
    assert risk.propose_equity_qty(book, replace(six, qty=D(1)), now=NOW, controls=staged) == 0
    # pending (in-flight) starter buys are valued from the live book
    pending = snapshot(stock("BBB", 30, "Industrials"), cash="94000",
                       orders=(_order("CCC", qty="30", done="0"),))
    assert risk.evaluate_trade(pending, six, controls=starters("BBB", "CCC")).ok
    assert risk.evaluate_trade(pending, six, controls=starters("BBB", "CCC", DDD=6)).reasons == (
        "starter_exposure_cap",)
    # a full-size holding is not starter exposure, and a full-size buy is not capped
    assert risk.evaluate_trade(book, six, controls=starters()).ok
    eight = buy(qty="70", raw_conviction=8, effective_conviction=8)
    assert risk.evaluate_trade(book, eight, controls=staged).ok


def test_starter_without_a_starter_book_fails_closed(risk):
    six = buy(qty="10", raw_conviction=6, effective_conviction=6)
    assert risk.evaluate_trade(snapshot(), six).reasons == ("starter_exposure_unknown",)


def _order(symbol, **kw):
    from tests.test_risk_projection import order
    return order(symbol, **kw)


# ---------------------------------------------------------------- options
def test_option_spread_floor_is_seven(risk):
    assert risk.evaluate_trade(snapshot(), option(raw_conviction=7, effective_conviction=7)).ok
    assert "conviction_floor" in risk.evaluate_trade(
        snapshot(), option(raw_conviction=7, effective_conviction=6)).reasons
    assert "conviction_floor" in risk.evaluate_trade(
        snapshot(), option(raw_conviction=6, effective_conviction=7)).reasons  # raw floor stays 7


def _proposal(conviction, **kw):
    return build_proposal(underlying="AAA", direction=OptDirection.BULLISH, conviction=conviction, spot=100.0,
                          today=TODAY, now=OPT_NOW, s=OptionsSettings(), trading_days=td, **kw)


def test_single_leg_stays_at_nine_and_seven_is_spread_only():
    assert _proposal(9, chain=chain()).strategy is Strategy.LONG_CALL
    assert _proposal(8, chain=chain()).strategy is Strategy.BULL_CALL_SPREAD
    assert _proposal(7, chain=chain()).strategy is Strategy.BULL_CALL_SPREAD
    lone = chain(strikes=(100,))  # no second strike: no spread can be built
    assert isinstance(_proposal(8, chain=lone), Proposal)  # existing single fallback at 8 is unchanged
    assert isinstance(_proposal(7, chain=lone), Rejection)  # a conviction-7 idea never opens a lone option
    assert isinstance(_proposal(7, chain=chain(), shapes=("single",)), Rejection)


# --------------------------------------------------------- research gate
def _gate(payload, *, risk_off=False):
    health = SimpleNamespace(research_entry_blockers=lambda *_: (), risk_off=lambda _now: risk_off)
    ledger = SimpleNamespace(current_thesis=lambda _: SimpleNamespace(thesis_id="thesis", payload=payload))
    return ResearchGate(ledger, health, Config)


def _thesis(grade, *, job="weekly", direction="BUY"):
    return {"draft": {"symbol": "ABC", "direction": direction}, "job": job,
            "generated_at": NOW, "inputs_as_of": NOW, "raw_conviction": grade, "effective_conviction": grade}


def test_gate_base_floor_is_six_and_risk_off_raises_it_one_step():
    assert _gate(_thesis(6)).is_entry_eligible("ABC", NOW).ok
    assert not _gate(_thesis(5)).is_entry_eligible("ABC", NOW).ok
    assert not _gate(_thesis(6), risk_off=True).is_entry_eligible("ABC", NOW).ok
    assert _gate(_thesis(7), risk_off=True).is_entry_eligible("ABC", NOW).ok


@pytest.mark.parametrize("job", ["news", "earnings"])
def test_news_buy_seven_passes_and_six_is_refused(job):
    assert _gate(_thesis(7, job=job)).is_entry_eligible("ABC", NOW).ok
    refused = _gate(_thesis(6, job=job)).is_entry_eligible("ABC", NOW)
    assert not refused.ok and "conviction_below_floor_or_invalid" in refused.reasons
    assert _gate(_thesis(7, job=job), risk_off=True).is_entry_eligible("ABC", NOW).ok  # max(7, 6 + 1)


def test_bearish_options_thesis_keeps_raw_seven():
    assert _gate(_thesis(7, direction="BEARISH")).is_entry_eligible("ABC", NOW).ok
    assert not _gate(_thesis(6, direction="BEARISH")).is_entry_eligible("ABC", NOW).ok


# ------------------------------------------------------- ledger + engine
def _linked(ledger, rows):
    """Opening buys, each made from its own linked ledger thesis (grades on the thesis)."""
    out = []
    for symbol, raw, eff, meta in rows:
        tid = ledger.record_thesis(symbol, {"draft": {"symbol": symbol, "direction": "BUY"},
                                            "raw_conviction": raw, "effective_conviction": eff},
                                   "entry_candidate", activate=True)
        out.append(NewIntent(symbol, "buy", f"{symbol}:{tid}", thesis_ids=(tid,), meta=meta))
    return ledger.enqueue_intents(out)


def _states(ledger):
    return sorted((sym, state) for sym, state, _grade in ledger.starter_commitments(now=NOW))


def test_starter_session_cap_and_starter_book(tmp_path):
    ledger = make_ledger(tmp_path)
    day = NOW.date()
    a, b, c, full = _linked(ledger, [(s, g, g, {"effective_conviction": g, "raw_conviction": g})
                                     for s, g in [("AAA", 6), ("BBB", 6), ("CCC", 6), ("DDD", 8)]])
    reserve = {"new_stock_session": day, "new_stock_limit": 5}
    assert ledger.staged_starters(6, 7, now=NOW) == {"AAA": 6, "BBB": 6, "CCC": 6}
    claimed = ledger.claim_intent(a, starter_limit=2, starter_grade=6, **reserve)
    assert claimed.meta["starter"] is True and claimed.meta["starter_grade"] == 6
    ledger.claim_intent(b, starter_limit=2, starter_grade=6, **reserve)
    with pytest.raises(NewStockEntryRefused) as capped:
        ledger.claim_intent(c, starter_limit=2, starter_grade=6, **reserve)
    assert capped.value.code == "starter_session_cap"
    assert "starter" not in ledger.claim_intent(full, **reserve).meta  # full size is not a starter
    assert _states(ledger) == [("AAA", "in_flight"), ("BBB", "in_flight")]
    assert ledger.starter_commitments(now=NOW)[0][2] == 6
    assert ledger.staged_starters(6, 7, now=NOW) == {"CCC": 6}
    ledger.ack_intent(b, IntentStatus.SUBMITTED)
    ledger.ack_intent(b, IntentStatus.CANCELLED, meta={"filled_qty": 0})
    assert _states(ledger) == [("AAA", "in_flight")]  # a cancelled, unfilled starter is gone
    assert ledger.claim_intent(c, starter_limit=2, starter_grade=6, **reserve).status is IntentStatus.SUBMITTING


def test_ambiguous_and_partially_filled_cancelled_starters_stay_committed(tmp_path):
    ledger = make_ledger(tmp_path)
    reserve = {"new_stock_session": NOW.date(), "new_stock_limit": 5}
    a, b = ledger.enqueue_intents([NewIntent(s, "buy", s, meta={"effective_conviction": 6, "raw_conviction": 6})
                                   for s in ("AAA", "BBB")])
    for i in (a, b):
        ledger.claim_intent(i, starter_limit=2, starter_grade=6, **reserve)
    ledger.ack_intent(a, IntentStatus.AMBIGUOUS)
    ledger.ack_intent(b, IntentStatus.SUBMITTED)
    ledger.ack_intent(b, IntentStatus.CANCELLED, meta={"filled_qty": 10})  # partial fill, then cancelled
    assert _states(ledger) == [("AAA", "in_flight"), ("BBB", "unlinked_fill")]


def test_starter_graduates_only_on_a_filled_top_up(tmp_path):
    ledger = make_ledger(tmp_path)
    (a,) = ledger.enqueue_intents([NewIntent("AAA", "buy", "AAA", meta={"effective_conviction": 6,
                                                                        "raw_conviction": 6})])
    ledger.claim_intent(a, starter_limit=2, starter_grade=6, new_stock_session=NOW.date(), new_stock_limit=5)
    ledger.ack_intent(a, IntentStatus.SUBMITTED)
    ledger.ack_intent(a, IntentStatus.FILLED, meta={"filled_qty": 30})
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, entry_intent_id) VALUES ('pos-0001','AAA',?)",
                  (a,))
    assert _states(ledger) == [("AAA", "open")]
    top_ups = ledger.enqueue_intents([
        NewIntent("AAA", "buy", f"AAA:add:{n}", position_id="pos-0001",
                  meta={"effective_conviction": 8, "raw_conviction": 8}) for n in range(2)])
    with ledger.store.transaction() as c:
        c.execute("UPDATE order_intents SET status='cancelled', meta_json=json_set(meta_json,'$.filled_qty',5)"
                  " WHERE intent_id=?", (top_ups[0],))
    assert _states(ledger) == [("AAA", "open")]  # a cancelled top-up, even partly filled, does not graduate it
    with ledger.store.transaction() as c:
        c.execute("UPDATE order_intents SET status='filled' WHERE intent_id=?", (top_ups[1],))
    assert _states(ledger) == []  # a filled top-up (8+) graduates the starter


def test_handoff_waiting_starter_buys_are_staged(tmp_path):
    from stock_agent.research_store import ResearchStore

    ledger = make_ledger(tmp_path)
    research = ResearchStore(ledger.store, Config)
    ledger.store.apply_migrations()
    for n, (symbol, raw, eff, owner) in enumerate(
            [("AAA", 6, 6, False), ("BBB", 6, 7, False), ("CCC", 8, 8, False), ("DDD", 7, 7, True)]):
        meta = {"raw_conviction": raw, "effective_conviction": eff}
        if owner:
            meta["owner_directive_added"] = "2026-11-23"
        tid = ledger.record_thesis(symbol, {"draft": {"symbol": symbol, "direction": "BUY"},
                                            "raw_conviction": raw, "effective_conviction": eff},
                                   "entry_candidate", activate=True)
        intent = NewIntent(symbol, "buy", f"handoff:{n}", thesis_ids=(tid,), meta=meta, session_date=NOW.date(),
                           next_attempt_at=NOW, expires_at=NOW + timedelta(hours=4))
        research.stage_pending_buy(f"key-000{n}", tid, intent, "none")
    # raw 6 promoted to effective 7 is still a starter; full-size and owner buys are not
    assert ledger.staged_starters(6, 7, now=NOW) == {"AAA": 6, "BBB": 6}
    assert ledger.staged_starters(6, 7, now=NOW + timedelta(hours=5)) == {}  # expired handoffs drop out


def thesis_buy(eng, symbol, grade, *, raw=None, cited=True, meta_grade=None, ref=50):
    """An opening buy linked to a ledger thesis (grades on the thesis; optional stale meta copy)."""
    raw = grade if raw is None else raw
    evidence = [{"evidence_id": "issuer:0001", "url": "https://example.com/ir/0001", "title": "Results",
                 "snippet": "Quarterly results press release.", "published_at": "2026-11-20T12:00:00+00:00"}]
    payload = {"draft": {"symbol": symbol, "direction": "BUY",
                         "claims": [{"text": "Results beat.", "evidence_ids": ["issuer:0001"] if cited else []}]},
               "raw_conviction": raw, "effective_conviction": grade, "evidence": evidence,
               "inputs_as_of": "2026-11-23T14:00:00+00:00"}
    tid = eng.ledger.record_thesis(symbol, payload, "entry_candidate", activate=True,
                                   generated_at=eng.now())
    copy = meta_grade if meta_grade is not None else grade
    ids = eng.ledger.enqueue_intents([NewIntent(
        symbol, "buy", f"t:{symbol}:{tid}", thesis_ids=(tid,), reference_price=D(ref), origin="prescan",
        meta={"effective_conviction": copy, "raw_conviction": copy if meta_grade is not None else raw,
              "sector": "Technology"})])
    return eng.ledger.get_intent(ids[0])


def test_engine_buys_two_starters_then_refuses_a_third(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    for symbol in ("AAA", "BBB", "CCC", "DDD"):
        world.price(symbol, 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)

    async def go():
        out = []
        for symbol, grade in (("AAA", 6), ("BBB", 6), ("CCC", 6), ("DDD", 8)):
            out.append(await eng.execute_intent(thesis_buy(eng, symbol, grade)))
        return out

    first, second, third, full = asyncio.run(go())
    assert first.status == second.status == full.status == IntentStatus.FILLED
    assert third.status == IntentStatus.SKIPPED and third.code == "starter_session_cap"
    assert 55 <= first.filled_qty <= 60  # 3% of the fake's 100,000 equity at about 50
    assert 130 <= full.filled_qty <= 140  # conviction 8 keeps its 7% tier
    bought = [body for sev, title, body in eng.alerts if title == "Bought AAA"]
    assert bought and "starter (conviction 6)" in bought[0]
    assert not any("starter" in body for sev, title, body in eng.alerts if title == "Bought DDD")
    rows = [r for r in eng.ledger.journal.read({"execution.buy_funnel"}) if r.get("code") == "starter_session_cap"]
    assert [r["symbol"] for r in rows] == ["CCC"]
    did, passed = ReportBuilder(Config, ledger=eng.ledger)._daily_decisions_summary(
        world.clock.now_et().date(), [])
    assert any("Bought AAA" in line and "starter (conviction 6)" in line for line in did), did
    assert any("Bought DDD" in line and "starter" not in line for line in did), did
    assert any("CCC" in line and "starter (conviction 6) per-session limit" in line for line in passed), passed


def test_engine_refuses_conviction_five(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    it = enqueue(eng, "AAA", "buy", ref=50, effective_conviction=5, raw_conviction=5)
    res = asyncio.run(eng.execute_intent(replace(it, origin="prescan")))
    assert res.status == IntentStatus.SKIPPED and "conviction_floor" in res.reason
    assert not [o for o in world.alpaca.orders.values() if o.side == "buy"]


@pytest.mark.parametrize("cap", [0.02, 0.04])
def test_engine_starter_exposure_cap_is_a_distinct_code(world, tmp_path, monkeypatch, cap):
    monkeypatch.setattr(Config, "STARTER_MAX_EXPOSURE_PCT", cap)
    world.clock.set_et(2026, 11, 23, 10, 0)
    for symbol in ("AAA", "BBB"):
        world.price(symbol, 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)

    async def go():
        out = []
        for symbol in ("AAA", "BBB"):
            out.append(await eng.execute_intent(thesis_buy(eng, symbol, 6)))
        return out

    first, second = asyncio.run(go())
    assert first.status == IntentStatus.FILLED
    if cap == 0.02:  # the first starter fits only 2%; nothing is left for the second
        assert first.filled_qty <= 40
        assert second.status == IntentStatus.SKIPPED and second.code == "starter_exposure_cap"
        assert "starter_exposure_cap" in second.reason and "starter (conviction 6) exposure cap (2%" in second.reason
    else:  # like every other cap, the second starter is sized down to the room left (about 1%)
        assert second.status == IntentStatus.FILLED and second.filled_qty <= 21


def test_top_up_still_needs_eight(risk):
    held = snapshot(stock("ALFA", 30, "Industrials", stop="90"), cash="97000")
    seven = buy(qty="1", kind=TradeKind.ADD, raw_conviction=7, effective_conviction=7,
                last_filled_conviction=6, thesis_change="strengthened", mark_price=D(100))
    assert risk.evaluate_trade(held, seven).reasons == ("top_up_conviction",)
    eight = replace(seven, raw_conviction=8, effective_conviction=8)
    assert risk.evaluate_trade(held, eight).ok


# ------------------------------------------- release 15 risk-review fixes
def test_unresolved_starter_commitment_is_reserved_not_zero(risk):
    # reviewer repro: an AMBIGUOUS starter with no live order + two visible 3% starters + a 3% candidate
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    assert risk.evaluate_trade(book, six, controls=starters("BBB", "CCC")).ok  # 9% with nothing hidden
    for state in ("in_flight", "unlinked_fill", "open"):  # unresolved, or missing from the live book
        hidden = starters("BBB", "CCC", commitments=[("DDD", state, 6)])
        assert risk.evaluate_trade(book, six, controls=hidden).reasons == ("starter_exposure_cap",), state
    unknown = starters("BBB", commitments=[("DDD", "in_flight", None)])
    assert risk.evaluate_trade(book, six, controls=unknown).reasons == ("starter_exposure_unknown",)


def test_in_flight_starter_counts_at_least_its_tier(risk):
    # a partly visible in-flight starter (1% working) still reserves its full 3% tier
    book = snapshot(stock("BBB", 30, "Industrials"), cash="94000", orders=(_order("CCC", qty="10", done="0"),))
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    assert risk.evaluate_trade(book, six, controls=starters("BBB", commitments=[("CCC", "in_flight", 6)])).ok
    three = starters("BBB", commitments=[("CCC", "in_flight", 6), ("DDD", "in_flight", 6)])
    assert risk.evaluate_trade(book, six, controls=three).reasons == ("starter_exposure_cap",)


def test_raw_six_promoted_to_seven_is_still_a_three_percent_starter(risk):
    # reviewer repro: raw 6 / effective 7 must not be sized as a 5% full-size buy
    promoted = buy(qty="1", raw_conviction=6, effective_conviction=7)
    assert risk.propose_equity_qty(snapshot(), promoted, now=NOW, controls=starters()) == 30
    assert risk.evaluate_trade(snapshot(), replace(promoted, qty=D(31)), controls=starters()).reasons == (
        "sizing_limit",)
    assert risk.evaluate_trade(snapshot(), replace(promoted, qty=D(30))).reasons == ("starter_exposure_unknown",)
    full = buy(qty="1", raw_conviction=7, effective_conviction=6)  # raw 7 demoted to 6 stays a starter too
    assert risk.propose_equity_qty(snapshot(), full, now=NOW, controls=starters()) == 30


def test_engine_raw_six_effective_seven_buys_a_flagged_starter(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    res = asyncio.run(eng.execute_intent(thesis_buy(eng, "AAA", 7, raw=6)))
    assert res.status == IntentStatus.FILLED and 55 <= res.filled_qty <= 60  # 3%, not 5%
    meta = eng.ledger.get_intent(res.intent_id).meta
    assert meta["starter"] is True and meta["starter_grade"] == 6
    assert any("starter (conviction 6)" in body for _sev, title, body in eng.alerts if title == "Bought AAA")


def test_engine_sizes_from_the_ledger_thesis_not_the_staged_copy(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    stale = thesis_buy(eng, "AAA", 6, meta_grade=8)  # staged meta says 8/8, the thesis says 6/6
    res = asyncio.run(eng.execute_intent(stale))
    assert res.status == IntentStatus.FILLED and 55 <= res.filled_qty <= 60
    assert eng.ledger.get_intent(res.intent_id).meta["starter"] is True


def test_engine_opening_buy_with_a_missing_thesis_is_refused(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    it = enqueue(eng, "AAA", "buy", ref=50)
    it = replace(it, origin="prescan", thesis_ids=("th-0000",))
    res = asyncio.run(eng.execute_intent(it))
    assert res.status == IntentStatus.SKIPPED and res.code == "research_stale"


def test_engine_starter_needs_cited_dated_primary_evidence(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    for symbol in ("AAA", "BBB"):
        world.price(symbol, 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    res = asyncio.run(eng.execute_intent(thesis_buy(eng, "AAA", 6, cited=False)))
    assert res.status == IntentStatus.SKIPPED and res.code == "starter_no_primary_evidence"
    assert not [o for o in world.alpaca.orders.values() if o.side == "buy"]
    full = asyncio.run(eng.execute_intent(thesis_buy(eng, "BBB", 8, cited=False)))
    assert full.status == IntentStatus.FILLED  # the guard is for starters only
    did, passed = ReportBuilder(Config, ledger=eng.ledger)._daily_decisions_summary(
        world.clock.now_et().date(), [])
    assert any("AAA" in line and "starter (conviction 6) needs at least one cited, dated primary" in line
               for line in passed), passed


def test_concurrent_starters_are_serialised_by_the_capital_lock(world, tmp_path, monkeypatch):
    # The exposure check runs before the claim, outside the ledger transaction; the capital lock
    # (always wired by the scheduler) keeps snapshot -> risk -> claim -> submit sequential.
    monkeypatch.setattr(Config, "STARTER_MAX_EXPOSURE_PCT", 0.04)
    world.clock.set_et(2026, 11, 23, 10, 0)
    for symbol in ("AAA", "BBB"):
        world.price(symbol, 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)

    async def go():
        eng._capital_lock = asyncio.Lock()
        a, b = thesis_buy(eng, "AAA", 6), thesis_buy(eng, "BBB", 6)
        return await asyncio.gather(eng.execute_intent(a), eng.execute_intent(b))

    first, second = asyncio.run(go())
    bought = sum(r.filled_qty or 0 for r in (first, second) if r.status == IntentStatus.FILLED)
    assert bought * 50 <= 0.04 * 100_000 * 1.01  # together within the 4% cap


def test_scheduler_wires_one_capital_lock():
    import inspect

    from stock_agent import scheduler

    src = inspect.getsource(scheduler)
    # The IBKR build picks CapitalLock (desk) or asyncio.Lock; either way one lock is shared.
    assert src.count("self.capital_lock = ") == 1
    assert src.count("capital_lock=self.capital_lock") >= 2  # execution and options


# ------------------------------------------------------- LIVE isolation
def test_live_mode_keeps_the_pre_release_floors(monkeypatch, risk):
    from stock_agent.config import conviction_setting

    monkeypatch.setattr(Config, "MODE", "LIVE")
    assert conviction_setting(Config, "MIN_CONVICTION") == 7 and not is_starter(6, Config)
    assert conviction_setting(Config, "OPTIONS_MIN_EFFECTIVE_CONVICTION") == 8
    assert load_options_settings(Config, {}).min_effective_conviction == 8
    live = RiskManager(Config)
    six = buy(qty="1", raw_conviction=6, effective_conviction=6)
    assert "conviction_floor" in live.evaluate_trade(snapshot(), six, controls=starters()).reasons
    assert "conviction_floor" in live.evaluate_trade(
        snapshot(), option(raw_conviction=7, effective_conviction=7)).reasons
    monkeypatch.setattr(Config, "STARTER_ALLOW_LIVE", True)
    monkeypatch.setattr(Config, "OPTIONS_SPREAD_7_ALLOW_LIVE", True)
    assert conviction_setting(Config, "MIN_CONVICTION") == 6 and is_starter(6, Config)
    assert load_options_settings(Config, {}).min_effective_conviction == 7
    monkeypatch.setattr(Config, "MODE", "PAPER")
    monkeypatch.setattr(Config, "STARTER_ALLOW_LIVE", False)
    assert conviction_setting(Config, "MIN_CONVICTION") == 6  # PAPER is unaffected by the flags


def test_ibkr_live_trading_counts_as_live_for_the_floors(monkeypatch):
    from stock_agent.config import conviction_setting

    monkeypatch.setattr(Config, "BROKER", "ibkr")
    monkeypatch.setattr(Config, "MODE", "PAPER")
    monkeypatch.setattr(Config, "IBKR_ALLOW_LIVE", False)
    assert conviction_setting(Config, "MIN_CONVICTION") == 6  # IBKR paper keeps starters
    # IBKR_ALLOW_LIVE permits a real-money account even if MODE was left at PAPER.
    monkeypatch.setattr(Config, "IBKR_ALLOW_LIVE", True)
    assert conviction_setting(Config, "MIN_CONVICTION") == 7 and not is_starter(6, Config)
    assert load_options_settings(Config, {}).min_effective_conviction == 8
    monkeypatch.setattr(Config, "MODE", "LIVE")
    monkeypatch.setattr(Config, "IBKR_ALLOW_LIVE", False)
    assert conviction_setting(Config, "MIN_CONVICTION") == 7
    assert load_options_settings(Config, {}).min_effective_conviction == 8
    monkeypatch.setattr(Config, "STARTER_ALLOW_LIVE", True)
    monkeypatch.setattr(Config, "IBKR_ALLOW_LIVE", True)
    assert conviction_setting(Config, "MIN_CONVICTION") == 6  # explicit opt-in still works
    s = load_settings({"BROKER": "ibkr", "STOCK_AGENT_MODE": "LIVE"})
    assert s.STARTER_ALLOW_LIVE is False and s.OPTIONS_SPREAD_7_ALLOW_LIVE is False


@pytest.mark.parametrize("allow_live", ["unset", None, "false", "False", 0, ""])
def test_ibkr_paper_needs_allow_live_exactly_false(allow_live):
    from stock_agent.config import is_paper

    cfg = SimpleNamespace(MODE="PAPER", BROKER="ibkr")
    if allow_live != "unset":
        cfg.IBKR_ALLOW_LIVE = allow_live
    assert is_paper(cfg) is False
    cfg.IBKR_ALLOW_LIVE = False
    assert is_paper(cfg) is True
    assert is_paper(SimpleNamespace(MODE="PAPER", BROKER="alpaca")) is True


def test_live_isolation_settings_never_fail_startup():
    s = load_settings({})
    assert s.STARTER_ALLOW_LIVE is False and s.OPTIONS_SPREAD_7_ALLOW_LIVE is False
    on = load_settings({"STARTER_ALLOW_LIVE": "true", "OPTIONS_SPREAD_7_ALLOW_LIVE": "true"})
    assert on.STARTER_ALLOW_LIVE is True and on.OPTIONS_SPREAD_7_ALLOW_LIVE is True


# ------------------------------------------------- research gate extras
def _owner_thesis(grade):
    return {**_thesis(grade, job="prescan"), "adjustment_reason": "owner_directive",
            "owner_directive_added": "2026-11-23", "owner_conviction": grade, "generated_at": None}


def test_cautious_owner_stock_buy_at_seven_now_passes_the_floor():
    # documented, accepted change: cautious floor is base + 1 = 7, so an owner 7 is no longer floored
    seven = _gate(_owner_thesis(7), risk_off=True).is_entry_eligible("ABC", NOW, allow_owner=True)
    assert "conviction_below_floor_or_invalid" not in seven.reasons
    six = _gate(_owner_thesis(6), risk_off=True).is_entry_eligible("ABC", NOW, allow_owner=True)
    assert "conviction_below_floor_or_invalid" in six.reasons


def test_risk_off_that_raises_counts_as_risk_off():
    def broken(_now):
        raise RuntimeError("macro state unreadable")

    health = SimpleNamespace(research_entry_blockers=lambda *_: (), risk_off=broken)
    ledger = SimpleNamespace(current_thesis=lambda _: SimpleNamespace(thesis_id="thesis", payload=_thesis(6)))
    refused = ResearchGate(ledger, health, Config).is_entry_eligible("ABC", NOW)
    assert not refused.ok and "conviction_below_floor_or_invalid" in refused.reasons
    ledger7 = SimpleNamespace(current_thesis=lambda _: SimpleNamespace(thesis_id="thesis", payload=_thesis(7)))
    assert ResearchGate(ledger7, health, Config).is_entry_eligible("ABC", NOW).ok


# ----------------------------------------------- re-review fixes (309b98f)
def _filled_unlinked_starter(ledger, symbol="DDD"):
    (i,) = ledger.enqueue_intents([NewIntent(symbol, "buy", f"{symbol}:fill",
                                             meta={"effective_conviction": 6, "raw_conviction": 6})])
    ledger.claim_intent(i, starter_limit=2, starter_grade=6, new_stock_session=NOW.date(), new_stock_limit=5)
    ledger.ack_intent(i, IntentStatus.SUBMITTED, broker_order_id=f"ord-{symbol}-0001")
    ledger.ack_intent(i, IntentStatus.FILLED, meta={"filled_qty": 30})
    return i


def test_unlinked_filled_starter_never_expires_by_age(tmp_path):
    # reviewer repro: reconcile imported DDD without linking its entry intent
    ledger = make_ledger(tmp_path)
    _filled_unlinked_starter(ledger)
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, opened_at) VALUES ('pos-0001','DDD',?)",
                  ("2026-11-23T15:00:00+00:00",))
    for days in (2, 4, 30):
        assert ("DDD", "unlinked_fill") in _states_at(ledger, NOW + timedelta(days=days)), days


def test_unlinked_filled_starter_needs_a_broker_replay_to_flat(tmp_path):
    ledger = make_ledger(tmp_path)
    _filled_unlinked_starter(ledger)  # FILLED 30 shares, no link
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, opened_at, closed_at, close_cause) "
                  "VALUES ('pos-0001','DDD','2099-01-01T14:00:00+00:00','2099-01-02T15:00:00+00:00',"
                  "'unexplained')")
    assert _states(ledger) == [("DDD", "unlinked_fill")]  # closed on absence, no entry fill known
    _act(ledger, 1, "buy", 30, ts="2099-01-01T14:00:00+00:00", order_id="ord-DDD-0001")
    assert _states(ledger) == [("DDD", "unlinked_fill")]  # entry fill alone: +30
    _act(ledger, 2, "sell", 10)
    assert _states(ledger) == [("DDD", "unlinked_fill")]  # +20
    _act(ledger, 3, "sell", 20)
    assert _states(ledger) == []  # replayed to flat from the entry's own fill
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, opened_at) VALUES ('pos-0002','DDD',"
                  "'2099-01-03T15:00:00+00:00')")
    assert _states(ledger) == [("DDD", "unlinked_fill")]  # something is open again


def test_unlinked_fill_held_in_the_book_blocks_on_day_four(risk):
    # two other 3% starters + unlinked DDD still held at 3% + a proposed 3% -> refused
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"),
                    stock("DDD", 30, "Industrials"), cash="91000")
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    held = starters("BBB", "CCC", commitments=[("DDD", "unlinked_fill", 6)])
    assert risk.evaluate_trade(book, six, controls=held).reasons == ("starter_exposure_cap",)
    working = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000",
                       orders=(_order("DDD", qty="5", done="0"),))
    assert risk.evaluate_trade(working, six, controls=held).reasons == ("starter_exposure_cap",)
    # reviewer repro: absent from the snapshot (no sell proof) still reserves its 3% tier
    flat = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    assert risk.evaluate_trade(flat, six, controls=held).reasons == ("starter_exposure_cap",)


def test_staged_grades_come_from_the_linked_thesis(tmp_path):
    from stock_agent.research_store import ResearchStore

    ledger = make_ledger(tmp_path)
    research = ResearchStore(ledger.store, Config)
    ledger.store.apply_migrations()
    # reviewer repro: linked thesis 6/6, staged copy 8/8
    _linked(ledger, [("AAA", 6, 6, {"effective_conviction": 8, "raw_conviction": 8}),
                     ("BBB", 8, 8, {"effective_conviction": 6, "raw_conviction": 6})])
    tid = ledger.record_thesis("CCC", {"draft": {"symbol": "CCC", "direction": "BUY"},
                                       "raw_conviction": 6, "effective_conviction": 6},
                               "entry_candidate", activate=True)
    research.stage_pending_buy("key-0001", tid, NewIntent(
        "CCC", "buy", "handoff:1", thesis_ids=(tid,), meta={"raw_conviction": 8, "effective_conviction": 8},
        session_date=NOW.date(), next_attempt_at=NOW, expires_at=NOW + timedelta(hours=4)), "none")
    ledger.enqueue_intents([NewIntent("DDD", "buy", "DDD:gone", thesis_ids=("th-0000",),
                                      meta={"raw_conviction": 8, "effective_conviction": 8})])
    # AAA and CCC are starters by their theses; BBB is full size; an unreadable thesis reserves a starter
    assert ledger.staged_starters(6, 7, now=NOW) == {"AAA": 6, "CCC": 6, "DDD": 6}


def test_engine_refuses_an_ordinary_opening_buy_without_a_thesis(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    ids = eng.ledger.enqueue_intents([NewIntent("AAA", "buy", "t:AAA:none", reference_price=D(50), origin="prescan",
                                                meta={"effective_conviction": 8, "raw_conviction": 8,
                                                      "sector": "Technology"})])
    res = asyncio.run(eng.execute_intent(eng.ledger.get_intent(ids[0])))
    assert res.status == IntentStatus.SKIPPED and res.code == "research_stale"
    assert not [o for o in world.alpaca.orders.values() if o.side == "buy"]


def test_only_the_research_pipeline_creates_opening_buys_and_always_links_a_thesis():
    import inspect
    import pathlib

    from stock_agent import research_pipeline

    root = pathlib.Path(research_pipeline.__file__).parent
    makers = sorted(p.name for p in root.glob("*.py") if "NewIntent(" in p.read_text())
    # execution.py and scheduler.py only create sells (hard stops, trims)
    assert makers == ["execution.py", "research_pipeline.py", "scheduler.py"]
    src = inspect.getsource(research_pipeline.ResearchPipeline._intent)
    assert "thesis_ids=thesis_ids" in src


def _states_at(ledger, when):
    return sorted((sym, state) for sym, state, _grade in ledger.starter_commitments(now=when))


def test_reviewer_repro_filled_starter_missing_from_a_fresh_snapshot(tmp_path, risk):
    # SQLite FILLED 30 DDD, no sell; the fresh broker snapshot omits DDD (visibility lag);
    # two other visible 3% starters + a 3% candidate must be refused, not accepted
    ledger = make_ledger(tmp_path)
    _filled_unlinked_starter(ledger)
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    controls = starters("BBB", "CCC", commitments=ledger.starter_commitments(now=NOW))
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    assert risk.evaluate_trade(book, six, controls=controls).reasons == ("starter_exposure_cap",)
    visible = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"),
                       stock("DDD", 30, "Industrials"), cash="91000")
    assert risk.evaluate_trade(visible, six, controls=controls).reasons == ("starter_exposure_cap",)


# ------------------------------------------- re-review fix (7eb8655): linked starters
def _filled_linked_starter(ledger, symbol="DDD"):
    i = _filled_unlinked_starter(ledger, symbol)
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, opened_at, entry_intent_id) "
                  "VALUES ('pos-0001', ?, ?, ?)", (symbol, "2099-01-01T14:00:00+00:00", i))
    return i


def _act(ledger, n, side, qty, ts="2099-01-01T15:00:00+00:00", symbol="DDD", order_id=None):
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO broker_activities(activity_id, activity_type, ts, symbol, qty, side, order_id, "
                  "raw_json) VALUES (?, 'FILL', ?, ?, ?, ?, ?, '{}')",
                  (f"act-{n:04d}", ts, symbol, qty, side, order_id))


def _close_pos(ledger, cause, position_id="pos-0001", closed_at="2099-01-02T15:00:00+00:00"):
    with ledger.store.transaction() as c:
        c.execute("UPDATE positions_meta SET closed_at=?, close_cause=? WHERE position_id=?",
                  (closed_at, cause, position_id))


def test_reviewer_repro_linked_starter_closed_on_a_buy_fill_explanation(tmp_path, risk):
    # SQLite linked 30-share DDD starter, two other visible 3% starters, DDD missing from the
    # snapshot; reconcile closes DDD with a BUY-fill explanation and no sell at all
    ledger = make_ledger(tmp_path)
    _filled_linked_starter(ledger)
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)

    def reasons():
        controls = starters("BBB", "CCC", commitments=ledger.starter_commitments(now=NOW))
        return risk.evaluate_trade(book, six, controls=controls).reasons

    assert reasons() == ("starter_exposure_cap",)
    _act(ledger, 1, "buy", 30, ts="2099-01-01T14:00:00+00:00", order_id="ord-DDD-0001")
    _close_pos(ledger, "buy fill 30 @ 100 on 2099-01-01")
    assert _states(ledger) == [("DDD", "closed_unproven")]
    assert reasons() == ("starter_exposure_cap",)
    _close_pos(ledger, "unexplained")  # closed on mere absence
    assert reasons() == ("starter_exposure_cap",)
    _act(ledger, 2, "sell", 30)
    assert _states(ledger) == [] and reasons() == ()  # same proof as unlinked: replay to flat


def test_reviewer_repro_old_close_and_intervening_buy_do_not_retire_a_new_fill(tmp_path):
    # an OLD sell-fill close at T-15min, the new entry fill at T, +30 buy at T+1min, sell 30 at
    # T+2min: net +30, so the starter stays reserved
    ledger = make_ledger(tmp_path)
    _filled_unlinked_starter(ledger)
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, opened_at, closed_at, close_cause) "
                  "VALUES ('pos-0000','DDD','2099-01-01T13:00:00+00:00','2099-01-01T14:45:00+00:00',"
                  "'sell fill 30 @ 100 on 2099-01-01')")
    _act(ledger, 0, "sell", 30, ts="2099-01-01T14:44:00+00:00")  # before the entry: never counted
    _act(ledger, 1, "buy", 30, ts="2099-01-01T15:00:00+00:00", order_id="ord-DDD-0001")
    _act(ledger, 2, "buy", 30, ts="2099-01-01T15:01:00+00:00")
    _act(ledger, 3, "sell", 30, ts="2099-01-01T15:02:00+00:00")
    assert _states(ledger) == [("DDD", "unlinked_fill")]
    _act(ledger, 4, "sell", 30, ts="2099-01-01T15:03:00+00:00", symbol="EEE")  # other symbol
    assert _states(ledger) == [("DDD", "unlinked_fill")]
    _act(ledger, 5, "sell", 30, ts="2099-01-01T15:04:00+00:00")
    assert _states(ledger) == []


def test_entry_is_anchored_on_the_broker_fill_time_not_the_ledger_update(tmp_path):
    # the ledger observes FILLED (updated_at) after the broker fill and after the sale; a
    # legitimate sell between them still counts. With no entry broker fill, it stays reserved.
    ledger = make_ledger(tmp_path)
    i = _filled_linked_starter(ledger)
    with ledger.store.transaction() as c:
        c.execute("UPDATE order_intents SET updated_at='2099-01-05T15:00:00+00:00' WHERE intent_id=?", (i,))
    _close_pos(ledger, "sell fill 30 @ 100 on 2099-01-01")
    _act(ledger, 2, "sell", 30, ts="2099-01-01T15:00:00+00:00")
    assert _states(ledger) == [("DDD", "closed_unproven")]  # entry broker fill unknown
    _act(ledger, 1, "buy", 30, ts="2099-01-01T14:00:00+00:00", order_id="ord-DDD-0001")
    assert _states(ledger) == []


def test_reviewer_repro_real_refresh_closes_a_missing_linked_starter_on_its_buy_fill(world, tmp_path, monkeypatch):
    # real Ledger.refresh on the stub broker: the starter fills, then the broker omits DDD;
    # reconcile closes the row with an INFO "buy fill" cause, but no sale exists, so it stays reserved
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("DDD", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    res = asyncio.run(eng.execute_intent(thesis_buy(eng, "DDD", 6)))
    assert res.status == IntentStatus.FILLED
    asyncio.run(eng.ledger.refresh("fixture"))
    assert _states(eng.ledger) == [("DDD", "open")]
    del world.alpaca.positions["DDD"]
    asyncio.run(eng.ledger.refresh("fixture"))
    (row,) = eng.ledger.store.query("SELECT closed_at, close_cause FROM positions_meta WHERE symbol='DDD'")
    assert row["closed_at"] and str(row["close_cause"]).startswith("buy fill")
    assert _states(eng.ledger) == [("DDD", "closed_unproven")]


# ------------------------------------------- re-review fix (1e1f49c)
def test_reviewer_repro_entry_fill_not_fully_ingested_keeps_the_reservation(tmp_path, risk):
    # FILLED 30 durably, only one entry BUY 10 ingested, SELL 10, nothing open: stays reserved
    ledger = make_ledger(tmp_path)
    _filled_unlinked_starter(ledger)
    _act(ledger, 1, "buy", 10, ts="2099-01-01T14:00:00+00:00", order_id="ord-DDD-0001")
    _act(ledger, 2, "sell", 10)
    assert _states(ledger) == [("DDD", "unlinked_fill")]
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    controls = starters("BBB", "CCC", commitments=ledger.starter_commitments(now=NOW))
    assert risk.evaluate_trade(book, six, controls=controls).reasons == ("starter_exposure_cap",)
    _act(ledger, 3, "buy", 20, ts="2099-01-01T14:01:00+00:00", order_id="ord-DDD-0001")
    _act(ledger, 4, "sell", 20)
    assert _states(ledger) == []  # all 30 accounted for and replayed to flat


def test_unknown_filled_qty_keeps_the_reservation(tmp_path):
    ledger = make_ledger(tmp_path)
    i = _filled_unlinked_starter(ledger)
    with ledger.store.transaction() as c:
        c.execute("UPDATE order_intents SET meta_json=json_remove(meta_json,'$.filled_qty') WHERE intent_id=?", (i,))
    _act(ledger, 1, "buy", 30, ts="2099-01-01T14:00:00+00:00", order_id="ord-DDD-0001")
    _act(ledger, 2, "sell", 30)
    assert _states(ledger) == [("DDD", "unlinked_fill")]


def test_linked_partially_filled_still_working_reserves_the_full_tier(tmp_path, risk):
    # linked PARTIALLY_FILLED 10 of 30, the working remainder absent from the orders snapshot
    ledger = make_ledger(tmp_path)
    (i,) = ledger.enqueue_intents([NewIntent("DDD", "buy", "DDD:part",
                                             meta={"effective_conviction": 6, "raw_conviction": 6})])
    ledger.claim_intent(i, starter_limit=2, starter_grade=6, new_stock_session=NOW.date(), new_stock_limit=5)
    ledger.ack_intent(i, IntentStatus.SUBMITTED, broker_order_id="ord-DDD-0001")
    ledger.ack_intent(i, IntentStatus.PARTIALLY_FILLED, meta={"filled_qty": 10})
    with ledger.store.transaction() as c:
        c.execute("INSERT INTO positions_meta(position_id, symbol, opened_at, entry_intent_id) "
                  "VALUES ('pos-0001','DDD','2099-01-01T14:00:00+00:00',?)", (i,))
    assert _states(ledger) == [("DDD", "in_flight")]
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"),
                    stock("DDD", 10, "Industrials"), cash="93000")
    six = buy(qty="30", raw_conviction=6, effective_conviction=6)
    controls = starters("BBB", "CCC", commitments=ledger.starter_commitments(now=NOW))
    assert risk.evaluate_trade(book, six, controls=controls).reasons == ("starter_exposure_cap",)


# ------------------------------------------- re-review fix (1527870)
def test_reviewer_repro_same_symbol_starter_with_an_unresolved_prior_commitment(risk):
    # prior-day DDD starter durably FILLED 30, not visible/linkable; other starters 6%; a new
    # DDD 3% starter must be refused (the identical EEE candidate hits the exposure cap)
    book = snapshot(stock("BBB", 30, "Industrials"), stock("CCC", 30, "Industrials"), cash="94000")
    controls = starters("BBB", "CCC", commitments=[("DDD", "unlinked_fill", 6)])
    ddd = replace(buy(qty="30", raw_conviction=6, effective_conviction=6), symbol="DDD")
    eee = replace(ddd, symbol="EEE")
    assert risk.evaluate_trade(book, ddd, controls=controls).reasons == ("starter_prior_commitment_unresolved",)
    assert risk.evaluate_trade(book, eee, controls=controls).reasons == ("starter_exposure_cap",)
    alone = starters(commitments=[("DDD", "in_flight", 6)])
    assert risk.evaluate_trade(snapshot(cash="100000"), ddd, controls=alone).reasons == (
        "starter_prior_commitment_unresolved",)


def test_engine_refuses_a_next_day_starter_over_an_unresolved_prior_fill(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("DDD", 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)
    (prior,) = eng.ledger.enqueue_intents([NewIntent("DDD", "buy", "DDD:prior",
                                                     meta={"effective_conviction": 6, "raw_conviction": 6})])
    eng.ledger.claim_intent(prior, starter_limit=2, starter_grade=6,
                            new_stock_session=world.clock.now_et().date() - timedelta(days=1), new_stock_limit=5)
    eng.ledger.ack_intent(prior, IntentStatus.SUBMITTED, broker_order_id="ord-DDD-0000")
    eng.ledger.ack_intent(prior, IntentStatus.FILLED, meta={"filled_qty": 30})
    cand = thesis_buy(eng, "DDD", 6)
    # the candidate's own row is excluded by intent id only; the prior DDD fill still counts
    assert [s for s, *_ in eng.ledger.starter_commitments(now=NOW, exclude_intent_id=cand.intent_id)] == ["DDD"]
    res = asyncio.run(eng.execute_intent(cand))
    assert res.status == IntentStatus.SKIPPED and res.code == "starter_prior_commitment_unresolved", res
    assert eng.ledger.get_intent(cand.intent_id).status == IntentStatus.SKIPPED
    assert not [o for o in world.alpaca.orders.values() if o.side == "buy"]
