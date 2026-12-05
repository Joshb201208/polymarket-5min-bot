import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from stock_agent.analyst import BEST_IDEAS_PROMPT_VERSION, THESIS_PROMPT_VERSION, Analyst
from stock_agent.config import Config
from stock_agent.ledger import IntentStatus, NewIntent, NewStockEntryRefused, ThesisRole
from stock_agent.llm_client import LLMClient
from stock_agent.market_calendar import Session
from stock_agent.research_gate import ResearchGate
from stock_agent.research_health import ResearchInputHealth
from stock_agent.research_pipeline import NewsEvent, ResearchPipeline, SecurityInputs, _EntryFunnel
from stock_agent.research_schemas import Evidence
from stock_agent.research_sources import ResearchSources
from stock_agent.research_store import ResearchStore
from stock_agent.screener import Candidate, Screener
from tests.exec_helpers import enqueue, make_engine
from tests.ledger_helpers import StubBroker, make_ledger
from tests.test_review_research import START, openai_only

FILING = "https://www.sec.gov/Archives/edgar/data/1/fixture.htm"
SECONDARY = "https://example.com/secondary"


def openai_search_pass(body):
    return bool(body.get("tools")) and "text" not in body


def original_input(body):
    data = json.loads(body["input"].split("INPUT_JSON:\n")[1])
    return data.get("original_input", data)


def response(body, *, direction="BUY", cite=FILING, conviction=7, symbol="ABC"):
    thesis = {
        "symbol": symbol, "direction": direction, "conviction": conviction,
        "summary": "Falsifiable business-quality case versus the reference price",
        "bull_case": "Recurring gross profit grows faster than sales", "bear_case": "Margin risk",
        "claims": [{"text": "Reported margin expanded", "evidence_ids": [cite]}],
        "catalysts": [], "risks": ["Margin reversion"], "thesis_break": "Reported margins revert",
        "target_price": None, "thesis_change": "new", "horizon_days": 35,
    }
    return httpx.Response(200, json={"status": "completed", "model": body["model"], "output": [
        {"type": "web_search_call", "status": "completed", "action": {"sources": [
            {"url": FILING, "title": "10-Q", "date": "2026-11-20T15:00:00+00:00"},
        ]}},
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(thesis)}]},
    ]})


def rig(tmp_path, *, supplied_url=SECONDARY, coverage=True, symbol="ABC"):
    clock = SimpleNamespace(t=START)
    now = lambda: clock.t  # noqa: E731
    config = openai_only(MODE="PAPER")
    ledger = make_ledger(tmp_path, StubBroker(), clock=now)
    work = ResearchStore(ledger.store, config)
    ledger.store.apply_migrations()
    calendar = SimpleNamespace(
        session_on=lambda d: Session(d, clock.t - timedelta(minutes=30), clock.t + timedelta(hours=6)),
        next_session=lambda _: None,
        is_open=lambda _: True,
    )
    background = Evidence(
        evidence_id="background", title="Background", url=supplied_url, publisher="Fixture",
        published_at=START - timedelta(hours=1), retrieved_at=START, snippet="Historical context",
    )

    class Prices:
        async def get_quotes(self, symbols, *, purpose, max_age_s):
            return SimpleNamespace(quotes={
                s: SimpleNamespace(price=Decimal(20), as_of=clock.t) for s in symbols
            })

    class News:
        items = ()

        async def poll_news(self, *args, **kwargs):
            return SimpleNamespace(ok=True, as_of=clock.t, covered_symbols={symbol} if coverage else set(),
                                   items=self.items if kwargs["include_market"] else ())

    async def universe():
        return [symbol]

    async def company(symbol):
        return SimpleNamespace(name="Example Devices", tradable=True, canonical_sector="Technology",
                               evidence=(background,), metrics={"revenue_growth_yoy": 0.11})

    news = News()
    sources = ResearchSources(Prices(), news, list_universe=universe, fetch_company=company,
                              asset_for=lambda _: SimpleNamespace(company_name="Example Devices Inc"))

    def pipeline(http):
        llm = LLMClient(config, client=http, spend=work, now=now)
        health = ResearchInputHealth(ledger, llm, news_ok=sources.news_ok, quote_ok=sources.quote_ok)
        return ResearchPipeline(config, ledger, calendar, Analyst(llm), work, sources,
                                ResearchGate(ledger, health, config), clock=now, focus=lambda **_: ())

    return clock, ledger, news, pipeline


@pytest.mark.parametrize(("url", "covered", "grounded", "proposed"), [
    (SECONDARY, True, True, True),
    (FILING, True, False, True),
    (SECONDARY, False, True, False),
])
def test_dated_secondary_does_not_disable_grounding_and_healthy_empty_news_can_buy(
    tmp_path, url, covered, grounded, proposed,
):
    _, ledger, _, pipeline = rig(tmp_path, supplied_url=url, coverage=covered)

    def endpoint(request):
        body = json.loads(request.content)
        if openai_search_pass(body):
            assert grounded
            return response(body)
        assert ("web_evidence" in body["input"]) == grounded
        assert "No discrete catalyst is required" in body["instructions"]
        assert "latest valid" in body["instructions"]
        return response(body)

    async def go():
        await ledger.refresh("test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            return await pipeline(http).run("prescan")

    outcome = asyncio.run(go())
    record = ledger.current_thesis("ABC").payload
    assert record["prompt_version"] == BEST_IDEAS_PROMPT_VERSION
    assert record["draft"]["catalysts"] == [] and record["effective_conviction"] == 7
    assert bool(outcome.intents) == proposed, outcome
    if proposed:
        assert outcome.intents[0].side == "buy"
    else:
        assert outcome.detail["entry_funnel"]["rejected_by_reason"] == {"news_stale_or_unavailable": 1}


@pytest.mark.parametrize("kind", ["prescan", "weekly", "midweek"])
def test_every_scheduled_job_gets_the_long_web_search_allowance(tmp_path, monkeypatch, kind):
    _, ledger, _, pipeline = rig(tmp_path)
    seen = []
    evaluate = Analyst.evaluate

    async def spy(self, data, **kwargs):
        seen.append(kwargs.get("long_search", False))
        return await evaluate(self, data, **kwargs)

    monkeypatch.setattr(Analyst, "evaluate", spy)

    async def go():
        await ledger.refresh("test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: response(json.loads(request.content)),
        )) as http:
            return await pipeline(http).run(kind)

    asyncio.run(go())
    assert seen == [True]


def test_best_ideas_rejects_hold_and_preserves_cautious_floor(tmp_path):
    clock, ledger, _, pipeline = rig(tmp_path)
    calls = []

    def endpoint(request):
        body = json.loads(request.content)
        if openai_search_pass(body):
            return response(body)
        calls.append(body)
        # a starter (6) is below the cautious floor (6 + 1)
        return response(body, direction="HOLD" if len(calls) == 1 else "BUY", conviction=6)

    async def go():
        await ledger.refresh("test")
        ledger.store.kv_set("research_market_regime", {"as_of": START.isoformat(), "regime": "cautious"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            pipe = pipeline(http)
            first = await pipe.run("prescan")
            assert not first.intents and ledger.current_thesis("ABC") is None
            clock.t += timedelta(minutes=1)
            await ledger.refresh("test")
            return await pipe.run("weekly")

    outcome = asyncio.run(go())
    assert not outcome.intents
    assert outcome.detail["entry_funnel"]["rejected_by_reason"]["conviction_below_floor"] == 1


@pytest.mark.parametrize(("score", "nominated"), [(6, False), (7, True)])  # R15: BEARISH floor 8 -> 7
def test_scheduled_bearish_nomination_keeps_existing_options_floor_and_route(tmp_path, score, nominated):
    _, ledger, _, pipeline = rig(tmp_path, symbol="MSFT")

    async def go():
        await ledger.refresh("test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: response(json.loads(req.content), direction="BEARISH", conviction=score, symbol="MSFT"),
        )) as http:
            return await pipeline(http).run("prescan")

    outcome = asyncio.run(go())
    assert not outcome.intents
    assert bool(outcome.option_candidates) is nominated
    if nominated:
        idea, = outcome.option_candidates
        assert (idea.symbol, idea.direction, idea.source) == ("MSFT", "BEARISH", "research")
    else:
        assert outcome.detail["entry_funnel"]["rejected_by_reason"]["conviction_below_floor"] == 1


def test_indirect_symbol_cap_survives_restart_without_blocking_issuer_specific_news(tmp_path):
    clock, ledger, news, pipeline = rig(tmp_path)
    calls = []

    def story(key, title):
        return SimpleNamespace(symbols=("ABC",), materiality_score=9, story_id=key,
                               publisher="Fixture", url=f"https://example.com/{key}", snippet="Facts",
                               headline=title, published_at=clock.t, retrieved_at=clock.t)

    def endpoint(request):
        body = json.loads(request.content)
        assert "fresh material news story now" in body["instructions"]
        assert "No discrete catalyst is required" not in body["instructions"]
        calls.append(body)
        return response(body, direction="HOLD", cite="background")

    async def go():
        await ledger.refresh("test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            news.items = (story("market-1", "Other issuer leads the market"),)
            await pipeline(http).run("news")
            ledger.store.close()
            ledger.store.open()
            news.items = (story("market-2", "Unrelated sector news"), story("direct-1", "Example Devices lifts outlook"))
            second = await pipeline(http).run("news")
            assert second.detail["entry_funnel"]["rejected_by_reason"]["indirect_news_symbol_cap"] == 1
            again = await pipeline(http).run("news")
            assert "indirect_news_symbol_cap" not in again.detail["entry_funnel"]["rejected_by_reason"]
            clock.t += timedelta(days=1)
            await ledger.refresh("new NY day")
            news.items = (story("market-3", "Broader market rallies"),)
            await pipeline(http).run("news")

    asyncio.run(go())
    assert len(calls) == 3
    assert ledger.current_thesis("ABC").payload["prompt_version"] == THESIS_PROMPT_VERSION


@pytest.mark.parametrize(("job", "direction", "grade", "effect", "change", "context", "retain"), [
    ("news", "BUY", 6, "neutral", "unchanged", "current", True),
    ("news", "HOLD", 5, "neutral", "unchanged", "current", True),
    ("market_move", "INSUFFICIENT_EVIDENCE", 4, "neutral", "unchanged", "current", True),
    ("news", "BUY", 8, "neutral", "unchanged", "current", False),
    ("news", "AVOID", 5, "neutral", "unchanged", "current", False),
    ("market_move", "BEARISH", 5, "neutral", "unchanged", "current", False),
    ("news", "HOLD", 5, "negative", "unchanged", "current", False),
    ("news", "HOLD", 5, "neutral", "weakened", "current", False),
    ("market_move", "HOLD", 5, "unclear", "unchanged", "current", False),
    ("news", "HOLD", 5, None, "unchanged", "current", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "held", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "previous_day", False),
    ("market_move", "HOLD", 5, "neutral", "unchanged", "changed_in_flight", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "uncited_claim", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "invalidation_claim", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "material_issuer_paraphrase", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "material_issuer_threshold", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "sec_citation", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "undated_sec_citation", False),
    ("news", "HOLD", 5, "neutral", "unchanged", "old_sec_citation", True),
    ("news", "HOLD", 5, "neutral", "unchanged", "scheduled_buy_six", True),
])
def test_scheduled_entry_only_survives_an_explicitly_neutral_unheld_update(
    tmp_path, job, direction, grade, effect, change, context, retain,
):
    clock, ledger, _, make_pipe = rig(tmp_path)
    session = Session(START.date(), START - timedelta(minutes=30), START + timedelta(hours=5))
    baseline_at = START - timedelta(days=1, hours=1) if context == "previous_day" else START - timedelta(hours=1)
    baseline = ledger.record_thesis(
        "ABC", {"job": "prescan", "effective_conviction": 6 if context == "scheduled_buy_six" else 7,
                "inputs_as_of": (baseline_at - timedelta(minutes=5)).isoformat(),
                "draft": {"direction": "BUY", "thesis_break": "Reported margins revert"}},
        ThesisRole.ENTRY_CANDIDATE, decision_id=f"prescan:{baseline_at.date()}:ABC",
        generated_at=baseline_at, activate=True,
    )
    evidence_url = FILING if context == "material_issuer_paraphrase" or context.endswith("sec_citation") else SECONDARY
    published = {
        "sec_citation": baseline_at - timedelta(minutes=1),  # New since inputs, even if before generation.
        "undated_sec_citation": None,
        "old_sec_citation": baseline_at - timedelta(minutes=10),
    }.get(context, START)
    evidence = Evidence(evidence_id="trigger", title="Example Devices updates outlook", url=evidence_url,
                        published_at=published, retrieved_at=START, publisher="Fixture", snippet="Fixture results")
    security = SecurityInputs("ABC", "Example Devices", "Technology", Decimal(20), START, True,
                              evidence=(evidence,))
    story = NewsEvent(
        "ABC", "story", evidence, 5 if context == "material_issuer_threshold" else 9,
        issuer_specific=context in {"material_issuer_paraphrase", "material_issuer_threshold"},
    ) if job == "news" else None
    expected_scope = context not in {"held", "previous_day"}
    scopes = []

    def endpoint(request):
        body = json.loads(request.content)
        if openai_search_pass(body):
            return response(body)
        scoped = "scheduled_entry_effect" in body["text"]["format"]["schema"]["properties"]
        scopes.append(scoped)
        raw = response(body, direction=direction, conviction=grade, cite="trigger").json()
        item = raw["output"][-1]["content"][0]
        draft = json.loads(item["text"])
        draft["thesis_change"] = change
        if scoped and effect is not None:
            draft["scheduled_entry_effect"] = effect
        if context == "uncited_claim":
            draft["claims"][0]["evidence_ids"] = []
        if context == "invalidation_claim":
            draft["claims"][0]["text"] = "Reported margins revert"
        if context == "material_issuer_paraphrase":
            draft["claims"][0]["text"] = (
                "Issuer reports gross margin fell from 42% to 29% and cuts full-year guidance"
            )
        if context.endswith("sec_citation"):
            draft["claims"][0]["evidence_ids"] = [FILING]
        if context == "changed_in_flight":
            ledger.record_thesis("ABC", {"draft": {"direction": "AVOID"}}, ThesisRole.ENTRY_CANDIDATE, activate=True)
        item["text"] = json.dumps(draft)
        return httpx.Response(200, json=raw)

    async def go():
        await ledger.refresh("fixture")
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            pipe = make_pipe(http)
            assert pipe.store.claim_work("fixture", "ABC", clock.t)
            holding = SimpleNamespace(meta=None) if context == "held" else None
            await pipe._review(job, "fixture", security, holding, story, session, clock.t, _EntryFunnel())
            return pipe.store.work_state("fixture")

    work = asyncio.run(go())
    updated = ledger.get_thesis(work["thesis_id"])
    assert ledger.current_thesis("ABC").thesis_id == (baseline if retain else updated.thesis_id)
    assert scopes == [expected_scope]
    assert updated.payload.get("retained_scheduled_thesis_id") == (baseline if retain else None)
    assert updated.payload.get("scheduled_entry_effect") == (effect if expected_scope else None)
    if job == "news":
        reaction, = ledger.journal.read({"news_reaction"})
        assert reaction["thesis_id"] == updated.thesis_id
        assert reaction.get("retained_scheduled_thesis_id") == (baseline if retain else None)
    events = [row for row in ledger.journal.read({"thesis"}) if row["thesis_id"] == updated.thesis_id]
    assert len(events) == 1 and events[0]["activated"] is not retain


def test_indirect_quota_is_per_symbol_and_same_story_may_retry(tmp_path):
    ledger = make_ledger(tmp_path)
    work = ResearchStore(ledger.store, openai_only())
    ledger.store.apply_migrations()
    day = START.date().isoformat()
    assert work.reserve_indirect_news(day, "ABC", "a")
    assert work.reserve_indirect_news(day, "ABC", "a")
    assert not work.reserve_indirect_news(day, "ABC", "b")
    assert work.reserve_indirect_news(day, "XYZ", "b")


def test_scheduled_screener_drops_relative_strength_weight_without_erasing_other_factors():
    names = [
        Candidate("AAA", "a", "Technology", True, {"revenue_growth_yoy": .20, "relative_strength": -.9}),
        Candidate("BBB", "b", "Technology", True, {"revenue_growth_yoy": .10, "relative_strength": .9}),
    ]
    row, _ = Screener.rank(names, include_relative_strength=False)
    assert row["symbol"] == "AAA" and "relative_strength" not in row["scores"]
    assert row["composite"] == pytest.approx((30 * 7.5 + 55 * 5) / 85)
    assert "relative_strength" in Screener.rank(names)[0]["scores"]


def test_session_reservations_survive_restart_and_release_on_zero_fill(tmp_path):
    ledger = make_ledger(tmp_path)
    day = START.date()
    reserve = {"new_stock_session": day, "new_stock_limit": 2}
    issuer_a, alias, issuer_b, third, fourth = ledger.enqueue_intents([
        NewIntent(s, "buy", s, origin=origin) for s, origin in
        [("GOOGL", "prescan"), ("GOOG", "news"), ("BBB", "weekly"), ("CCC", "market_move"), ("DDD", "earnings")]
    ])
    ledger.claim_intent(issuer_a, **reserve)
    ledger.ack_intent(issuer_a, IntentStatus.SUBMITTED)
    ledger.ack_intent(issuer_a, IntentStatus.PARTIALLY_FILLED, meta={"filled_qty": 1})
    ledger.ack_intent(issuer_a, IntentStatus.CANCELLED)
    ledger.claim_intent(issuer_b, **reserve)
    ledger.store.close()
    ledger = make_ledger(tmp_path)
    ledger.mark_submitting_ambiguous()
    with pytest.raises(NewStockEntryRefused) as same:
        ledger.claim_intent(alias, **reserve)
    assert same.value.code == "new_stock_issuer_already_admitted"
    with pytest.raises(NewStockEntryRefused) as full:
        ledger.claim_intent(third, **reserve)
    assert full.value.code == "new_stock_session_cap"
    ledger.ack_intent(issuer_b, IntentStatus.CANCELLED, meta={"filled_qty": 0})
    assert ledger.claim_intent(third, **reserve).status is IntentStatus.SUBMITTING
    assert ledger.claim_intent(
        fourth, new_stock_session=day + timedelta(days=1), new_stock_limit=2,
    ).status is IntentStatus.SUBMITTING


@pytest.mark.parametrize(("override", "expected"), [(None, 3), (2, 2)])
def test_common_execution_cap_journals_excess_without_order(world, tmp_path, monkeypatch, override, expected):
    if override is not None:
        monkeypatch.setattr(Config, "MAX_NEW_STOCK_POSITIONS_PER_SESSION", override)
    world.clock.set_et(2026, 11, 23, 10, 0)
    entries = [("AAA", "prescan"), ("BBB", "news"), ("CCC", "market_move"), ("DDD", "earnings")]
    for symbol, _ in entries:
        world.price(symbol, 50, spread=0.02)
    eng = make_engine(world, tmp_path, monkeypatch)

    async def go():
        results = []
        for symbol, origin in entries:
            it = enqueue(eng, symbol, "buy", ref=50)
            results.append(await eng.execute_intent(replace(it, origin=origin)))
        return results

    results = asyncio.run(go())
    assert all(r.status == IntentStatus.FILLED for r in results[:expected])
    assert all(r.status == IntentStatus.SKIPPED and r.code == "new_stock_session_cap" for r in results[expected:])
    assert {o.symbol for o in world.alpaca.orders.values() if o.side == "buy"} == {
        symbol for symbol, _ in entries[:expected]
    }
    rows = [r for r in eng.ledger.journal.read({"execution.buy_funnel"}) if r.get("code") == "new_stock_session_cap"]
    assert [(r["stage"], r["symbol"], r["origin"]) for r in rows] == [
        ("skipped", symbol, origin) for symbol, origin in entries[expected:]
    ]


@pytest.mark.parametrize(("floor", "grade", "kept"), [(6, 6, True), (7, 6, False), (7, 7, True), (5, 5, True)])
def test_scheduled_entry_retention_follows_the_configured_stock_floor(floor, grade, kept):
    from stock_agent.research_pipeline import _scheduled_entry_grade

    session = Session(START.date(), START - timedelta(minutes=30), START + timedelta(hours=5))
    thesis = SimpleNamespace(
        role=ThesisRole.ENTRY_CANDIDATE, decision_id=f"prescan:{session.date}:ABC", generated_at=START - timedelta(hours=1),
        payload={"job": "prescan", "effective_conviction": grade,
                 "draft": {"direction": "BUY", "thesis_break": "Reported margins revert"}},
    )
    assert _scheduled_entry_grade(thesis, "ABC", session, START, floor) == (grade if kept else None)


def test_live_mode_without_starter_flag_does_not_retain_a_grade_six_scheduled_buy():
    from stock_agent.config import conviction_setting

    live = SimpleNamespace(MODE="LIVE", MIN_CONVICTION=6, CONVICTION_FULL_SIZE_MIN=7)
    paper = SimpleNamespace(MODE="PAPER", MIN_CONVICTION=6, CONVICTION_FULL_SIZE_MIN=7)
    assert conviction_setting(live, "MIN_CONVICTION") == 7
    assert conviction_setting(paper, "MIN_CONVICTION") == 6
