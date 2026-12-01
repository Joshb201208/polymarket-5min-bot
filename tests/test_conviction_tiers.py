"""Release 15 conviction tiers: a conviction-6 starter, config-driven floors, starter caps."""
import asyncio
from dataclasses import replace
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
def starters(*symbols, **staged):
    return RiskControls(starter_book=StarterBook(frozenset(symbols), staged))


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
def test_starter_session_cap_and_starter_book(tmp_path):
    ledger = make_ledger(tmp_path)
    day = NOW.date()
    a, b, c, full = ledger.enqueue_intents([
        NewIntent(s, "buy", s, meta={"effective_conviction": g}) for s, g in
        [("AAA", 6), ("BBB", 6), ("CCC", 6), ("DDD", 8)]])
    reserve = {"new_stock_session": day, "new_stock_limit": 5}
    assert ledger.staged_starters(6, 7, now=NOW) == {"AAA": 6, "BBB": 6, "CCC": 6}
    assert ledger.claim_intent(a, starter_limit=2, **reserve).meta["starter"] is True
    ledger.claim_intent(b, starter_limit=2, **reserve)
    with pytest.raises(NewStockEntryRefused) as capped:
        ledger.claim_intent(c, starter_limit=2, **reserve)
    assert capped.value.code == "starter_session_cap"
    assert "starter" not in ledger.claim_intent(full, **reserve).meta  # full size is not a starter
    assert ledger.starter_symbols() == frozenset({"AAA", "BBB"})
    assert ledger.staged_starters(6, 7, now=NOW) == {"CCC": 6}
    ledger.ack_intent(b, IntentStatus.SUBMITTED)
    ledger.ack_intent(b, IntentStatus.CANCELLED, meta={"filled_qty": 0})
    assert ledger.starter_symbols() == frozenset({"AAA"})
    assert ledger.claim_intent(c, starter_limit=2, **reserve).status is IntentStatus.SUBMITTING


def test_engine_buys_two_starters_then_refuses_a_third(world, tmp_path, monkeypatch):
    world.clock.set_et(2026, 11, 23, 10, 0)
    for symbol in ("AAA", "BBB", "CCC", "DDD"):
        world.price(symbol, 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)

    async def go():
        out = []
        for symbol, grade in (("AAA", 6), ("BBB", 6), ("CCC", 6), ("DDD", 8)):
            it = enqueue(eng, symbol, "buy", ref=50, effective_conviction=grade, raw_conviction=grade)
            out.append(await eng.execute_intent(replace(it, origin="prescan")))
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
            it = enqueue(eng, symbol, "buy", ref=50, effective_conviction=6, raw_conviction=6)
            out.append(await eng.execute_intent(replace(it, origin="prescan")))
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
