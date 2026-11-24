"""Synthetic options evidence; no capture, external requests, or provider credentials."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from stock_agent.options_funnel import (
    CandidateSnapshot,
    CondorRanking,
    EventFacts,
    EvidenceRef,
    FlowNomination,
    HedgeFacts,
    NewsFacts,
    OptionsFunnel,
    StrategistBudget,
    StrategistPacket,
    TemplateFacts,
    ThesisFacts,
    VolFacts,
    _check,
    _strict_priority,
    nominate_flow,
    robust_flow_z,
    ticker_flow_window,
)
from stock_agent.options_native_vol import NativeVolProof
from stock_agent.options_strategist import OpenAIStrategist
from stock_agent.state_store import StateStore
from stock_agent.uw_client import FlowAlert, PremiumTick

NOW = datetime(2030, 1, 8, 16, tzinfo=UTC)
OLD = NOW - timedelta(seconds=10)
FUTURE = NOW + timedelta(seconds=30)
REF = EvidenceRef("ref", OLD, NOW, FUTURE)
ALERT = FlowAlert("flow-fingerprint", "ZZZ", OLD, Decimal(100000), Decimal(70000), None, False,
                  "ZZZ300215C00100000", False)
FLOW = FlowNomination(f"uw_flow:{ALERT.event_id}", "ZZZ")
ORDINARY = FlowNomination("orats-seed", "ZZZ", "orats_scan")
T = TemplateFacts("call_debit_spread", REF, True, True, True, True, True, True, False, False,
                  False, .9, .9, .9, .9, 3, .1, .02, True)
THESIS = ThesisFacts(REF, "thesis-1", True, True, "bullish", 8)
RICH = VolFacts(REF, True, True, True, 60, .32, .25, None, .01)
CHEAP = VolFacts(REF, True, True, True, 39, .20, .24, None, .01,
                 ex_earnings_iv_pair=True, forecast_asof=REF.observed_at)


def snapshot(**kwargs):
    return replace(CandidateSnapshot("ZZZ", NOW.date(), OLD, FUTURE, (T,)), **kwargs)


def check(s, n=ORDINARY, **adjustments):
    return _check(n, s, replace(T, **adjustments), NOW)


def test_flow_nominates_without_direction_and_cannot_authorize():
    assert nominate_flow([ALERT, ALERT], ["ZZZ"], NOW) == (FLOW,)
    assert nominate_flow([replace(ALERT, multi_leg=True)], ["ZZZ"], NOW) == ()
    assert nominate_flow([replace(ALERT, observed_at=NOW - timedelta(minutes=6))], ["ZZZ"], NOW) == ()
    s = snapshot(flow=ALERT)
    assert not check(s, FLOW)
    got = check(replace(s, thesis=THESIS), FLOW)
    assert got.kind == "equity_thesis" and "flow_plus_thesis" in got.predicates
    assert not check(replace(s, thesis=THESIS), replace(FLOW, key="wrong"))


def test_flow_and_material_news_still_need_independent_vol_authority():
    news = NewsFacts(REF, "story", 5, True, True)
    s = snapshot(news=news, flow=ALERT, vol=CHEAP)
    assert not check(replace(s, vol=None), FLOW, family="long_straddle")
    assert not check(replace(s, news=replace(news, same_issuer=False)), FLOW, family="long_straddle")
    got = check(s, FLOW, family="long_straddle")
    assert got.kind == "vol_cheap" and "flow_plus_news" in got.predicates


def test_fresh_equity_keeps_direction_and_single_floor_without_either_vendor():
    s = snapshot(thesis=THESIS)
    assert check(s).kind == "equity_thesis"
    assert not check(s, family="long_call")
    assert check(replace(s, thesis=replace(THESIS, effective_conviction=9)), family="long_call")
    assert not check(s, family="put_debit_spread")
    assert not check(s, qualified_pending_stock_buy=True)
    assert not check(s, stock_exit_working=True)
    assert not check(s, delta_agrees_with_research=False)
    assert not check(replace(s, thesis=replace(THESIS, evidence=replace(REF, available_at=FUTURE))))


def test_credit_eligibility_ignores_optional_flow_but_rejects_missing_required_inputs():
    s = snapshot(vol=RICH)
    assert check(s, family="put_credit_spread").kind == "vol_rich"
    assert not check(s, family="call_credit_spread")
    assert not check(s, family="put_credit_spread", orats_greeks=False)
    assert not check(s, family="put_credit_spread", no_earnings_through_expiry=False)
    assert not check(replace(s, vol=None), family="put_credit_spread")
    assert not check(replace(s, vol=replace(RICH, calendar_complete=False)), family="put_credit_spread")
    assert not check(replace(s, thesis=replace(THESIS, view="bearish")), family="put_credit_spread")
    assert not check(s, family="iron_condor")
    assert check(replace(s, symbol="SPY"), replace(ORDINARY, symbol="SPY"), family="iron_condor")
    assert not check(replace(s, condor_ranking=CondorRanking(REF, ("ZZZ",))), family="iron_condor", abs_net_delta=.121)


def test_native_credit_uses_distinct_proof_and_never_r10():
    cal = replace(REF, key="finnhub:ZZZ:2030-02-18:amc")
    native = NativeVolProof("ZZZ", .34, .24, 75, 202, 21, OLD, NOW + timedelta(seconds=15),
                            cal.key, date(2030, 2, 18), None)
    params = dict(family="put_credit_spread", native_vol=native, native_ref=REF,
                  native_calendar_ref=cal, native_trend_vs_ma20=.01, orats_greeks=False)
    out = check(snapshot(), **params)
    assert out.kind == "vol_rich" and "ex_earnings_iv_pair" not in out.predicates
    assert not check(snapshot(vol=RICH), **(params | {"native_vol": replace(native, iv_history_count=199)}))
    assert not check(snapshot(), **(params | {"native_calendar_ref": None}))
    assert not check(snapshot(thesis=replace(THESIS, view="bearish")), **params)


def test_native_cheap_cannot_use_an_orats_or_event_fallback():
    cal = replace(REF, key="finnhub:ZZZ:2030-02-18:bmo")
    native = NativeVolProof("ZZZ", .20, .25, 35, 200, 21, OLD, NOW + timedelta(seconds=15),
                            cal.key, date(2030, 2, 18), None)
    params = dict(family="long_straddle", long_vol_track="cheap", native_vol=native, native_ref=REF,
                  native_calendar_ref=cal, worst_debit_fraction_of_spot=.045)
    assert check(snapshot(), **params).kind == "vol_cheap"
    assert not check(snapshot(vol=CHEAP), **(params | {"worst_debit_fraction_of_spot": .06}))
    assert not check(snapshot(), **(params | {"long_vol_track": "event"}))


def test_r10_funnel_requires_post_seventh_session_cutoff_and_matched_pair():
    s = snapshot(vol=replace(RICH, ex_earnings_iv_pair=True))
    cutoff = NOW + timedelta(days=11, hours=5)
    inputs = {
        "family": "put_credit_spread", "no_earnings_through_expiry": False,
        "credit_earnings_date": (cutoff + timedelta(days=1)).date(),
        "credit_event_exit_at": cutoff, "credit_earnings_sessions": 8,
    }
    got = check(s, **inputs)
    assert got.credit_event_exit_at == cutoff and "ex_earnings_iv_pair" in got.predicates
    assert not check(s, **(inputs | {"credit_earnings_sessions": 7}))
    assert not check(s, **(inputs | {"credit_event_exit_at": None}))
    assert not check(replace(s, vol=RICH), **inputs)
    assert not check(s, **(inputs | {"family": "iron_condor"}))


@pytest.mark.parametrize(("family", "trend", "view"), [
    ("put_credit_spread", .02, "bearish"),
    ("call_credit_spread", -.02, "bullish"),
])
def test_active_opposite_verdict_below_open_threshold_vetoes_credit(family, trend, view):
    low = replace(THESIS, effective_conviction=7, view=view, gate_ok=False)
    s = snapshot(vol=replace(RICH, trend_vs_ma20=trend), thesis=low)
    assert not check(s, family=family)
    assert check(replace(s, thesis=replace(low, active=False)), family=family)
    aligned = replace(low, view="bullish" if view == "bearish" else "bearish")
    assert check(replace(s, thesis=aligned, vol=replace(RICH, trend_vs_ma20=-trend)), family=family)


def test_condor_requires_dated_top_ten_and_blocks_only_strong_directional_conflict():
    rank = CondorRanking(REF, ("ZZZ",))
    s = snapshot(vol=RICH, condor_ranking=rank)
    assert check(s, family="iron_condor").kind == "vol_rich"
    assert check(replace(s, thesis=replace(THESIS, effective_conviction=7)), family="iron_condor")
    assert not check(replace(s, thesis=THESIS), family="iron_condor")
    old = replace(rank, evidence=replace(REF, observed_at=NOW - timedelta(days=10, seconds=1)))
    assert not check(replace(s, condor_ranking=old), family="iron_condor")
    future = replace(rank, evidence=replace(REF, available_at=FUTURE))
    assert not check(replace(s, condor_ranking=future), family="iron_condor")
    not_top_ten = replace(rank, symbols=("ZZZ", *(f"Z{i:02}" for i in range(10))))
    assert not check(replace(s, condor_ranking=not_top_ten), family="iron_condor")


def test_vol_uses_observation_clock_with_only_verified_lag_not_chain_expiry():
    month_old = replace(REF, observed_at=NOW - timedelta(days=30))
    assert not check(snapshot(vol=replace(RICH, evidence=month_old)), family="put_credit_spread")
    delayed = replace(REF, observed_at=NOW - timedelta(seconds=930))
    s = snapshot(vol=replace(RICH, evidence=delayed))
    assert not check(s, family="put_credit_spread")
    assert check(replace(s, vol=replace(s.vol, verified_delay_seconds=900)), family="put_credit_spread")
    assert not check(replace(s, vol=replace(s.vol, verified_delay_seconds=800)), family="put_credit_spread")
    late = replace(REF, observed_at=NOW - timedelta(seconds=119))
    got = check(snapshot(vol=replace(RICH, evidence=late)), family="put_credit_spread")
    assert min(ref.expires_at for ref in got.evidence) == NOW + timedelta(seconds=1)


def test_long_vol_requires_point_in_time_calendar_or_named_timed_event():
    event = EventFacts(REF, "event-1", NOW + timedelta(days=2), True, 2, 6, .08, .06,
                       replace(REF, key="implied"), history_evidence=replace(REF, key="history"))
    s = snapshot(event=event)
    assert check(s, family="long_straddle").kind == "event_vol"
    assert not check(s, family="long_strangle", event_expiry_buffer=2)
    assert not check(s, family="long_strangle", worst_debit_fraction_of_spot=.078)
    assert not check(replace(s, event=replace(event, timing_confirmed=False)), family="long_straddle")
    assert not check(replace(s, event=replace(event, implied_evidence=None)), family="long_straddle")
    assert not check(replace(s, event=replace(event, history_evidence=None)), family="long_straddle")
    assert check(snapshot(vol=CHEAP), family="long_straddle").kind == "vol_cheap"
    assert not check(snapshot(vol=replace(CHEAP, comparable_forecast=False)), family="long_straddle")


def test_hedges_need_verified_stress_and_mandate_and_are_not_equity_entries():
    h = HedgeFacts(REF, True, True, True, 45, .30, 2, 0, .10, .10, "lot", 100, True, True)
    s = snapshot(hedge=h)
    assert check(s, family="protective_put", qualified_pending_stock_buy=True).kind == "protect_lot"
    assert not check(replace(s, hedge=replace(h, verified_shares=99)), family="protective_put")
    assert not check(s, family="index_put_hedge")
    benchmark = replace(s, symbol="SPY")
    n = replace(ORDINARY, symbol="SPY")
    assert check(benchmark, n, family="index_put_hedge").kind == "hedge_beta"
    assert not check(replace(benchmark, hedge=replace(h, mandate_budget_ok=False)), n, family="index_put_hedge")
    assert not check(replace(benchmark, hedge=replace(h, downside_improvement=.09)), n, family="index_put_hedge")


def test_optional_positioning_scores_do_not_assume_market_tide_semantics():
    ticks = [PremiumTick("ZZZ", NOW - timedelta(minutes=i), Decimal(4), Decimal(2), True) for i in range(1, 25)]
    window = ticker_flow_window(ticks + [replace(ticks[0], observed_at=NOW)], "ZZZ", end=NOW)
    assert window == 48
    assert ticker_flow_window(ticks[:-1], "ZZZ", end=NOW) is None
    assert ticker_flow_window([replace(t, incremental=None) for t in ticks], "ZZZ", end=NOW) is None
    assert ticker_flow_window(ticks + [replace(ticks[0], net_put=Decimal(55))], "ZZZ", end=NOW) is None
    assert robust_flow_z(window, map(Decimal, range(20))) > 0
    assert robust_flow_z(window, [Decimal(1)] * 20) is None


def test_strategist_hard_budget_and_duplicate_latch_survive_restart(tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.open()
    budget = StrategistBudget(store)
    assert budget.reserve("a" * 40, NOW.date(), 250_000, NOW)
    assert not budget.reserve("b" * 40, NOW.date(), 1, NOW)
    store.close()
    store.open()
    budget = StrategistBudget(store)
    assert not budget.reserve("a" * 40, NOW.date(), 1, NOW)
    for i in range(1, 5):
        now = NOW + timedelta(days=i)
        assert budget.reserve("a" * 40, now.date(), 250_000, now)
    now = NOW + timedelta(days=5)
    assert not budget.reserve("a" * 40, now.date(), 1, now)
    store.close()


def test_strategist_attempt_limit_and_tightened_caps(tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.open()
    budget = StrategistBudget(store, session_usd=.012, weekly_usd=.25)
    for i in range(12):
        assert budget.reserve(f"{i:040x}", NOW.date(), 800, NOW)
    assert not budget.reserve(f"{12:040x}", NOW.date(), 1, NOW)
    assert not StrategistBudget(store, session_usd=0).reserve("f" * 40, NOW.date(), 1, NOW)
    with pytest.raises(ValueError):
        StrategistBudget(store, session_usd=.26)
    store.close()


P = StrategistPacket("a" * 40, "iron_condor", "vol_rich", ("policy_preview", "typed_authority"),
                     ("b" * 24,), 85)
RESULT = {
    "candidate_id": P.candidate_id, "template_id": P.template_id, "verdict": "nominate",
    "claim_ids": list(P.claims), "veto": "none", "priority": 1,
}


@pytest.mark.parametrize("change", [
    {"priority": True}, {"candidate_id": "b" * 40}, {"template_id": "unknown"}, {"price": 1},
    {"claim_ids": ["typed_authority", "not_verified"]}, {"claim_ids": ["typed_authority"] * 2},
    {"veto": "conflict"}, {"verdict": "abstain"},
])
def test_strategist_rejects_any_extra_authority_or_missing_predicate(change):
    assert _strict_priority(P, RESULT) == 1
    assert _strict_priority(P, RESULT | change) is None


def test_strategy_http_transport_uses_fixed_no_tool_bounded_route():
    def handler(req):
        assert req.method == "POST" and req.url.host == "api.openai.com"
        body = json.loads(req.content)
        assert body["tools"] == [] and body["tool_choice"] == "none" and not body["store"]
        assert body["max_output_tokens"] == 400
        assert json.loads(body["input"])["candidate_id"] == P.candidate_id
        return httpx.Response(200, json={
            "status": "completed", "usage": {"input_tokens": 200, "output_tokens": 70}, "output": [
                {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": json.dumps(RESULT)},
                ]},
            ],
        })

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            route = OpenAIStrategist(client=client, enabled=True, api_key="not-a-real-key")
            assert route.max_cost_microusd == 800
            out = await route.choose(P, max_input_tokens=6000, max_output_tokens=400,
                                     deadline=datetime.now(UTC) + timedelta(seconds=5))
            assert _strict_priority(P, out) == 1

    asyncio.run(scenario())


def test_disabled_desk_or_wrong_nomination_never_calls_providers():
    async def load(*args, **kwargs):
        pytest.fail("provider called")

    for enabled, nomination in [
        (False, ORDINARY), (True, replace(ORDINARY, symbol="../bad")),
        (True, replace(ORDINARY, symbol=None)), (True, replace(ORDINARY, source="unapproved")),
    ]:
        f = OptionsFunnel(enabled=enabled, load=load, clock=lambda: NOW)
        assert asyncio.run(f.ideas(nomination, deadline=FUTURE)) == ()


@pytest.mark.parametrize(("queued", "canonical"), [
    ("scan", "orats_scan"), ("market_move", "rescan"), ("research", "equity_research"), ("news", "news"),
])
def test_persisted_nomination_sources_reach_snapshot_loader_as_canonical(queued, canonical):
    nominations = []

    async def load(nomination, *, deadline):
        assert deadline == FUTURE
        nominations.append(nomination)
        return None

    original = replace(ORDINARY, source=queued, direction="bearish", story_id="story-1")
    funnel = OptionsFunnel(enabled=True, load=load, clock=lambda: NOW)
    assert asyncio.run(funnel.ideas(original, deadline=FUTURE)) == ()
    (normalized,) = nominations
    assert normalized.source == canonical
    assert (normalized.key, normalized.symbol, normalized.story_id, normalized.direction) == (
        original.key, original.symbol, original.story_id, original.direction,
    )
    assert original.source == queued


def test_ranked_handoff_matches_A_contract_after_integration(tmp_path):
    shared = pytest.importorskip("stock_agent.options_ideas")
    clock = [NOW]
    seen = []

    async def load(nomination, *, deadline):
        assert nomination is ORDINARY and deadline > clock[0]
        return snapshot(thesis=replace(THESIS, effective_conviction=9),
                        templates=(replace(T, family="long_call", edge_band=.8), T))

    async def choose(packet, **kwargs):
        seen.append(packet)
        assert not hasattr(packet, "symbol")
        return RESULT | {"candidate_id": packet.candidate_id, "template_id": packet.template_id,
                         "claim_ids": list(packet.claims)}

    state = StateStore(tmp_path / "state.db")
    state.open()
    route = SimpleNamespace(choose=choose, max_cost_microusd=1000)
    funnel = OptionsFunnel(enabled=True, families=("long_call", "call_debit_spread"), load=load,
                           clock=lambda: clock[0], strategist=route, budget=StrategistBudget(state),
                           deterministic=())
    (desk,) = asyncio.run(funnel.ideas(ORDINARY, deadline=FUTURE))
    assert isinstance(desk, shared.DeskIdea) and desk.family_hint == "call_debit_spread"
    assert desk.proof.effective_conviction == 9 and len(seen) == 2
    assert asyncio.run(funnel.ideas(ORDINARY, deadline=FUTURE)) == ()
    # Independently authorized equity does not depend on the strategist,
    # budget, UW, or ORATS. Unapproved families remain unavailable.
    legacy = OptionsFunnel(enabled=True, families=("call_debit_spread",), load=load, clock=lambda: NOW)
    (desk,) = asyncio.run(legacy.ideas(ORDINARY, deadline=FUTURE))
    assert desk.family_hint == "call_debit_spread" and desk.proof.effective_conviction == 9
    state.close()
