"""Slice A: idea/proof validation, settings flags, Structure round-trip. Synthetic only."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import pytest

from stock_agent.options_book import Leg, Structure
from stock_agent.options_families import Family, Role, View, family_of
from stock_agent.options_ideas import (
    PROBATION_ONLY_SOURCES, DeskIdea, EntryProof, IdeaSource, ProofKind, idea_id_for, validate_idea, validate_proof,
)
from stock_agent.options_settings import OptionsSettings, load_options_settings
from stock_agent.options_structs import QuoteGrade, weakest

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def proof(**kw) -> EntryProof:
    base = dict(kind=ProofKind.VOL_RICH, version=1, underlying="SPY", view=View.RANGE,
                families=(Family.IRON_CONDOR,), predicates={"policy_preview": True, "conflict_clear": True, "typed_authority": True}, evidence_ids=("orats:snap1",),
                asof=NOW - timedelta(minutes=5), expires_at=NOW + timedelta(minutes=30))
    base.update(kw)
    return EntryProof(**base)


@pytest.mark.parametrize("kw,code", [
    ({}, None),
    ({"asof": datetime(2026, 11, 24, 14, 0)}, "naive_timestamp"),
    ({"asof": NOW + timedelta(seconds=1)}, "proof_from_future"),
    ({"expires_at": NOW}, "proof_expired"),
    ({"version": 0}, "proof_version"),
    ({"families": ()}, "proof_no_family"),
    ({"predicates": {}}, "proof_no_predicates"),
    ({"predicates": {"a": True, "b": False}}, "proof_predicate_false"),
    ({"evidence_ids": ()}, "proof_no_evidence"),
    ({"effective_conviction": 9}, "proof_invented_conviction"),
    ({"kind": ProofKind.EQUITY_THESIS}, "proof_missing_thesis"),
    ({"kind": ProofKind.EQUITY_THESIS, "thesis_id": "t1", "effective_conviction": 8}, "proof_family_not_authorised"),
    ({"kind": ProofKind.EQUITY_THESIS, "thesis_id": "t1", "effective_conviction": 8, "view": View.BULLISH,
      "families": (Family.LONG_CALL,)}, None),
    ({"kind": ProofKind.FLOW_PLUS_NEWS}, "proof_family_not_authorised"),
    ({"predicates": {"policy_preview": True, "conflict_clear": True}}, "proof_predicate_missing"),
    ({"predicates": {"policy_preview": True, "conflict_clear": True, "typed_authority": True, "vibes": True}},
     "proof_predicate_unknown"),
    ({"kind": ProofKind.PROTECT_LOT}, "proof_missing_lot"),
    ({"kind": ProofKind.EVENT_VOL}, "proof_missing_event"),
])
def test_validate_proof(kw, code):
    assert validate_proof(proof(**kw), NOW) == code


def test_validate_idea_and_ids():
    i = DeskIdea(idea_id_for(NOW.date(), "SPY", Role.INCOME, Family.IRON_CONDOR, "scan"), IdeaSource.ORATS_SCAN,
                 "SPY", Role.INCOME, proof(), 1.0, NOW, NOW + timedelta(minutes=20), family_hint=Family.IRON_CONDOR)
    assert validate_idea(i, NOW) is None
    assert i.idea_id == idea_id_for(NOW.date(), "spy", "income", "iron_condor", "scan")  # deterministic
    assert validate_idea(replace(i, underlying="QQQ"), NOW) == "idea_proof_underlying"
    assert validate_idea(replace(i, family_hint=Family.LONG_STRADDLE), NOW) == "idea_family_not_proved"
    assert validate_idea(replace(i, expires_at=NOW), NOW) == "idea_expired"
    assert PROBATION_ONLY_SOURCES == {IdeaSource.UW_FLOW}


def test_settings_flags_default_off_and_parse():
    s = load_options_settings(None)
    assert (s.engine_v2, s.desk_enabled) == (False, False)
    assert s.families == ("long_call", "long_put", "call_debit_spread", "put_debit_spread")
    s = load_options_settings({"OPTIONS_ENGINE_V2": "true", "OPTIONS_DESK_ENABLED": "1",
                               "OPTIONS_FAMILIES": " Iron_Condor, long_call ,iron_condor"})
    assert (s.engine_v2, s.desk_enabled, s.families) == (True, True, ("iron_condor", "long_call"))
    assert load_options_settings({"OPTIONS_ENGINE_V2": "maybe"}).engine_v2 is False
    assert OptionsSettings() == load_options_settings(None)
    # A config without MODE=PAPER gets the LIVE spread floor (fail closed).
    assert replace(OptionsSettings(), min_effective_conviction=8) == load_options_settings({})


def test_quote_grade_weakest():
    assert weakest([QuoteGrade.REALTIME, QuoteGrade.DELAYED]) is QuoteGrade.DELAYED
    assert weakest([QuoteGrade.REALTIME, QuoteGrade.UNAVAILABLE, QuoteGrade.INDICATIVE]) is QuoteGrade.UNAVAILABLE


def test_structure_new_fields_round_trip_and_old_reader_drops_them():
    st = Structure("s1", "SPY", "iron_condor", None, 1, "2026-12-26",
                   [Leg("SPY261226P00560000", "sell", "put", 560.0, "2026-12-26")], family="iron_condor", view="range",
                   role="income", max_profit=120.0, breakevens=[558.8, 581.2], net_open_ps=-1.2,
                   quote_grade="realtime", idea_id="i1", idea_source="orats_scan", policy_version="fam/iron_condor@1")
    d = asdict(st)
    back = Structure.from_dict(d)
    assert back == st and family_of(back.strategy, back.family) is Family.IRON_CONDOR
    # a 691e98a-era record (no new keys) still loads, and unknown future keys are ignored
    old = {k: v for k, v in d.items() if k in ("id", "underlying", "strategy", "direction", "qty", "expiry", "legs")}
    old["from_the_future"] = 1
    o = Structure.from_dict(old)
    assert o.family is None and family_of("bull_call_spread", o.family) is Family.CALL_DEBIT_SPREAD


def test_to_exec_legs_round_trip_with_c():
    from datetime import date

    from stock_agent.options_exec import close_legs
    from stock_agent.options_structs import LegSpec, to_exec_legs

    exp = date(2026, 12, 24)
    legs = [LegSpec("AAA261224P00095000", "sell", "put", 95.0, exp), LegSpec("AAA261224P00090000", "buy", "put", 90.0, exp)]
    opened = to_exec_legs(legs)
    assert [(e.side, e.intent) for e in opened] == [("sell", "sell_to_open"), ("buy", "buy_to_open")]
    closed = to_exec_legs(legs, closing=True)
    assert [(e.side, e.intent) for e in closed] == [("buy", "buy_to_close"), ("sell", "sell_to_close")]
    assert closed == close_legs(opened)
