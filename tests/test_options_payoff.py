"""Slice A: N-leg payoff engine, quote grade, family names, desk ideas, settings flags.

Synthetic strikes and prices only."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from stock_agent.options_book import Structure, _decode, _encode
from stock_agent.options_families import (
    LEGACY_STRATEGY, WAVE, Family, Role, View, family_of,
)
from stock_agent.options_ideas import (
    DeskIdea, EntryProof, IdeaSource, ProofKind, idea_id_for, validate_idea, validate_proof,
)
from stock_agent.options_payoff import payoff, payoff_at, scale
from stock_agent.options_policy import LegSpec as PolicyLegSpec
from stock_agent.options_settings import load_options_settings
from stock_agent.options_structs import LegSpec, QuoteGrade, weakest

E1 = date(2026, 12, 18)
E2 = date(2027, 1, 15)


def call(side: str, k: float, exp: date = E1, ratio: int = 1) -> LegSpec:
    return LegSpec(f"XYZ{k}C", side, "call", k, exp, ratio)


def put(side: str, k: float, exp: date = E1, ratio: int = 1) -> LegSpec:
    return LegSpec(f"XYZ{k}P", side, "put", k, exp, ratio)


# ------------------------------------------------------------------ payoff table
def test_alpaca_documented_call_credit_spread_example():
    # Level-3 page: 190/200 call credit spread for 5.00 -> margin 1,000, cost basis 500.
    r = payoff([call("sell", 190), call("buy", 200)], -5.0)
    assert (r.maint_margin, r.bp_required, r.max_loss, r.max_profit) == (1000.0, 500.0, 500.0, 500.0)
    assert r.breakevens == (195.0,)
    assert r.bounded and not r.multi_expiry


@pytest.mark.parametrize("legs,net,loss,profit,bes,bp", [
    ([call("buy", 100)], 3.0, 300.0, None, (103.0,), 300.0),
    ([put("buy", 100)], 2.5, 250.0, 9750.0, (97.5,), 250.0),
    ([call("buy", 100), call("sell", 110)], 4.0, 400.0, 600.0, (104.0,), 400.0),
    ([put("buy", 100), put("sell", 90)], 3.0, 300.0, 700.0, (97.0,), 300.0),
    ([put("sell", 95), put("buy", 90)], -1.2, 380.0, 120.0, (93.8,), 380.0),
    ([call("sell", 105), call("buy", 110)], -1.0, 400.0, 100.0, (106.0,), 400.0),
    ([call("buy", 100), put("buy", 100)], 6.0, 600.0, None, (94.0, 106.0), 600.0),
    ([call("buy", 105), put("buy", 95)], 3.0, 300.0, None, (92.0, 108.0), 300.0),
])
def test_family_payoffs(legs, net, loss, profit, bes, bp):
    r = payoff(legs, net)
    assert r.max_loss == loss and r.max_profit == profit and r.breakevens == bes and r.bp_required == bp


def test_iron_condor_max_loss_is_wider_wing_minus_credit_not_the_sum():
    legs = [put("buy", 88), put("sell", 95), call("sell", 105), call("buy", 110)]
    r = payoff(legs, -1.5)
    assert r.max_loss == 550.0  # (7 - 1.5) x 100, the wider put wing
    assert r.maint_margin == 700.0 and r.bp_required == 550.0
    assert r.max_profit == 150.0 and r.breakevens == (93.5, 106.5)
    assert r.assignment_notional == 20000.0


def test_naked_short_call_is_unbounded_and_refused():
    r = payoff([call("sell", 100)], -2.0)
    assert not r.bounded and r.reason == "unbounded_upside_loss" and r.max_loss == float("inf")


def test_ratio_spread_with_extra_short_call_is_unbounded():
    r = payoff([call("buy", 100), call("sell", 110, ratio=2)], 0.5)
    assert not r.bounded


def test_shares_cover_a_short_call():
    r = payoff([call("sell", 110)], -2.0, shares=100, share_basis=100.0)
    assert r.bounded and r.max_profit == 1200.0 and r.max_loss == 9800.0


def test_long_calendar_bounded_by_intrinsic_of_back_leg():
    r = payoff([call("sell", 100), call("buy", 100, E2)], 1.2)
    assert r.bounded and r.multi_expiry and r.max_loss == 120.0 and r.max_profit is None


def test_later_short_is_refused():
    r = payoff([call("buy", 100), call("sell", 100, E2)], -1.2)
    assert not r.bounded and r.reason == "uncovered_later_short"


def test_payoff_at_and_scale():
    legs = [call("buy", 100), call("sell", 110)]
    assert payoff_at(legs, 105.0) == 500.0 and payoff_at(legs, 200.0) == 1000.0
    s = scale(payoff(legs, 4.0), 3)
    assert (s.max_loss, s.max_profit, s.bp_required) == (1200.0, 1800.0, 1200.0)
    with pytest.raises(ValueError):
        scale(payoff(legs, 4.0), 0)


def test_bad_input():
    with pytest.raises(ValueError):
        payoff([], 1.0)
    with pytest.raises(ValueError):
        payoff([call("buy", 100, ratio=0)], 1.0)


def test_policy_legspec_is_the_shared_class():
    assert PolicyLegSpec is LegSpec


# ------------------------------------------------------------------ quote grade
def test_weakest_grade():
    assert weakest([QuoteGrade.REALTIME, "delayed"]) is QuoteGrade.DELAYED
    assert weakest(["realtime", "indicative", "delayed"]) is QuoteGrade.INDICATIVE
    assert weakest([]) is QuoteGrade.UNAVAILABLE
    assert weakest(["bogus"]) is QuoteGrade.UNAVAILABLE


# ------------------------------------------------------------------ families
def test_family_values_are_stable():
    assert [f.value for f in Family][:11] == [
        "long_call", "long_put", "call_debit_spread", "put_debit_spread", "put_credit_spread",
        "call_credit_spread", "iron_condor", "long_straddle", "long_strangle", "protective_put",
        "index_put_hedge"]
    assert LEGACY_STRATEGY["bull_call_spread"] is Family.CALL_DEBIT_SPREAD
    assert WAVE[Family.COLLAR] == 2 and WAVE[Family.CALENDAR] == 3
    assert family_of("bear_put_spread") is Family.PUT_DEBIT_SPREAD
    assert family_of("unknown", "iron_condor") is Family.IRON_CONDOR
    assert family_of("unknown") is None


# ------------------------------------------------------------------ structure fields
def test_new_structure_fields_round_trip_and_old_blobs_decode():
    st = Structure(id="s1", underlying="XYZ", strategy="put_credit_spread", direction="bull", qty=1,
                   expiry="2026-12-18", legs=[], family="put_credit_spread", net_open_ps=-1.2,
                   breakevens=[93.8], quote_grade="indicative", stage_at_entry="probation")
    structs, _, _ = _decode(_encode([st], {}, {}))
    assert structs[0] == st
    old = {"id": "s0", "underlying": "XYZ", "strategy": "long_call", "direction": "bull", "qty": 1,
           "expiry": "2026-12-18", "legs": []}
    s0 = Structure.from_dict(old)
    assert s0.family is None and s0.breakevens == []


# ------------------------------------------------------------------ ideas
NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _proof(**kw) -> EntryProof:
    base = dict(kind=ProofKind.VOL_RICH, version=1, underlying="SPY", view=View.BULLISH,
                families=(Family.PUT_CREDIT_SPREAD,), predicates={"policy_preview": True, "conflict_clear": True, "typed_authority": True}, evidence_ids=("ev1",),
                asof=NOW - timedelta(minutes=5), expires_at=NOW + timedelta(hours=1))
    base.update(kw)
    return EntryProof(**base)


@pytest.mark.parametrize("kw,reason", [
    ({}, None),
    ({"predicates": {"policy_preview": True, "trend": False}}, "proof_predicate_false"),
    ({"expires_at": NOW}, "proof_expired"),
    ({"asof": NOW + timedelta(seconds=1)}, "proof_from_future"),
    ({"effective_conviction": 8}, "proof_invented_conviction"),
    ({"kind": ProofKind.EQUITY_THESIS}, "proof_missing_thesis"),
    ({"kind": ProofKind.EQUITY_THESIS, "thesis_id": "t", "effective_conviction": 8, "families": (Family.LONG_CALL,)}, None),
    ({"kind": ProofKind.PROTECT_LOT}, "proof_missing_lot"),
    ({"kind": ProofKind.EVENT_VOL}, "proof_missing_event"),
    ({"evidence_ids": ()}, "proof_no_evidence"),
    ({"asof": datetime(2026, 11, 24, 14, 0)}, "naive_timestamp"),
])
def test_validate_proof(kw, reason):
    assert validate_proof(_proof(**kw), NOW) == reason


def test_validate_idea_and_id():
    iid = idea_id_for(NOW.date(), "spy", Role.INCOME, Family.PUT_CREDIT_SPREAD, "vol_rich@1")
    assert iid == idea_id_for(NOW.date(), "SPY", "income", "put_credit_spread", "vol_rich@1")
    idea = DeskIdea(iid, IdeaSource.ORATS_SCAN, "SPY", Role.INCOME, _proof(), 75.0, NOW, NOW + timedelta(hours=1),
                    family_hint=Family.PUT_CREDIT_SPREAD)
    assert validate_idea(idea, NOW) is None
    from dataclasses import replace
    assert validate_idea(replace(idea, underlying="QQQ"), NOW) == "idea_proof_underlying"
    assert validate_idea(replace(idea, family_hint=Family.IRON_CONDOR), NOW) == "idea_family_not_proved"


# ------------------------------------------------------------------ settings
def test_desk_flags_default_off_and_parse():
    s = load_options_settings({}, environ={})
    assert not s.engine_v2 and not s.desk_enabled
    assert s.families == ("long_call", "long_put", "call_debit_spread", "put_debit_spread")
    s = load_options_settings({"OPTIONS_ENGINE_V2": "true", "OPTIONS_DESK_ENABLED": True,
                               "OPTIONS_FAMILIES": " Iron_Condor, long_call,long_call"}, environ={})
    assert s.engine_v2 and s.desk_enabled and s.families == ("iron_condor", "long_call")
    assert load_options_settings({"OPTIONS_ENGINE_V2": "maybe"}, environ={}).engine_v2 is False
