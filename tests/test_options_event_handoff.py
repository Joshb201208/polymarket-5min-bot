"""Synthetic E→F→A handoff; broker writes are captured by FakeAlpaca."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from stock_agent.options_desk_engine import DeskHooks
from stock_agent.options_families import Family, View
from stock_agent.options_funnel import CandidateSnapshot, EvidenceRef, FlowNomination, OptionsFunnel, event_facts_from_orats
from stock_agent.options_ideas import ProofKind
from stock_agent.options_select import Selection
from stock_agent.orats_client import normalize_core_row, normalize_summary_row
from tests.fakes import occ_symbol
from tests.test_options_desk_engine import desk_manager, orats, run
from tests.test_options_funnel import T

SYMBOL = "AAA"
EXPIRY = date(2026, 12, 4)
# New York AMC on Nov 25, despite the UTC timestamp falling on Nov 26.
RELEASE = datetime(2026, 11, 26, 0, 30, tzinfo=UTC)


def _observed_event(now, **overrides):
    core = normalize_core_row({
        "ticker": SYMBOL, "nextErn": "2026-11-25", "nextErnTod": 3,
        "updatedAt": (now - timedelta(days=1)).isoformat(),
        **{f"ernDate{i}": str(day) for i, day in enumerate((
            date(2026, 8, 10), date(2026, 5, 10), date(2026, 2, 10),
            date(2025, 11, 10), date(2025, 8, 10), date(2025, 5, 10),
            date(2026, 11, 26),  # future leaked row excluded
        ), 1)},
        **{f"ernMv{i}": val for i, val in enumerate((8, -8.4, 7, 10, -8.4, 9, 60), 1)},
    })
    summary = normalize_summary_row({
        "ticker": SYMBOL, "quoteDate": (now - timedelta(seconds=30)).isoformat(),
        "updatedAt": now.isoformat(), "impliedEarningsMove": .070,
    })
    assert core and summary
    kw = dict(
        symbol=SYMBOL, core=core, summary=summary, core_fetched_at=now, summary_fetched_at=now,
        calendar_evidence=EvidenceRef("confirmed-release", now, now, now + timedelta(hours=1)),
        event_id="release", confirmed_at=RELEASE, confirmed_tod="amc", sessions_until=2, now=now,
    )
    return event_facts_from_orats(**(kw | overrides))


def _build_idea(world, expiry, event):
    now = world.clock.now()

    async def load(nomination, *, deadline):
        template = replace(
            T, family="long_straddle", evidence=EvidenceRef("priced", now, now, expiry),
            event_expiry_buffer=3, worst_debit_fraction_of_spot=.07993,
        )
        return CandidateSnapshot(SYMBOL, now.date(), now, expiry, (template,), event=event)

    async def choose(packet, **kwargs):
        return {
            "candidate_id": packet.candidate_id, "template_id": packet.template_id, "verdict": "nominate",
            "claim_ids": list(packet.claims), "veto": "none", "priority": 0,
        }

    funnel = OptionsFunnel(enabled=True, families=("long_straddle",), load=load, clock=world.clock.now,
                           strategist=SimpleNamespace(choose=choose, max_cost_microusd=1000),
                           budget=SimpleNamespace(reserve=lambda *args: True))
    return run(funnel.ideas(FlowNomination("event", SYMBOL, "orats_scan"), deadline=expiry))


def _seed_event_straddle(world):
    for kind, delta in (("call", .5), ("put", -.5)):
        world.alpaca.add_option_contract(SYMBOL, EXPIRY, kind, 100, open_interest=1000)
        sym = occ_symbol(SYMBOL, EXPIRY, kind, 100)
        world.alpaca.set_option_quote(sym, 3.99, 3.99)
        world.alpaca.set_option_greeks(sym, delta, .30)


def test_event_move_from_normalized_orats_reaches_A_and_sizes_at_exact_cent(world, tmp_path):
    hooks = DeskHooks(context=lambda now: "ctx", vol=orats, earnings=lambda s: (True, date(2026, 11, 25)),
                      dividends=lambda s: ())
    manager, risk = desk_manager(world, tmp_path, hooks=hooks, families=("long_straddle",))
    now = world.clock.now()
    deadline = now + timedelta(minutes=5)
    event = _observed_event(now)
    assert event.median_abs_move == pytest.approx(.084)
    assert event.implied_move == pytest.approx(.07) and event.prior_comparable_count == 6
    (idea,) = _build_idea(world, deadline, event)
    assert idea.proof.kind is ProofKind.EVENT_VOL and float(idea.meta["event_move"]) == pytest.approx(.084)
    assert idea.meta["event_move_asof"] == event.history_evidence.observed_at.isoformat()
    assert idea.meta["event_implied_asof"] == event.implied_evidence.observed_at.isoformat()
    assert idea.expires_at == now + timedelta(seconds=90)
    _seed_event_straddle(world)

    missing = replace(idea, meta={k: v for k, v in idea.meta.items() if k != "event_move"})
    stale = replace(idea, meta=dict(idea.meta, event_move_expires_at=now.isoformat()))
    for rejected in (missing, stale):
        out = run(manager.evaluate_idea(rejected, deadline=deadline))
        assert not out.opened and out.reason == "select: event_move_unavailable"
    assert not risk.intents and not world.orders_sent()
    put = occ_symbol(SYMBOL, EXPIRY, "put", 100)
    world.alpaca.set_option_quote(put, 4.00, 4.00)
    assert not isinstance(run(manager.preview(SYMBOL, Family.LONG_STRADDLE, View.LONG_VOL, idea=idea)), Selection)
    assert not run(manager.evaluate_idea(idea, deadline=deadline)).opened
    assert not risk.intents and not world.orders_sent()
    world.alpaca.set_option_quote(put, 3.99, 3.99)
    preview = run(manager.preview(SYMBOL, Family.LONG_STRADDLE, View.LONG_VOL, idea=idea))
    assert isinstance(preview, Selection) and preview.ladder_ps[-1] == pytest.approx(7.98)
    out = run(manager.evaluate_idea(idea, deadline=deadline))
    assert out.opened, out.reason
    assert risk.intents[0].option_entry_proof.kind is ProofKind.EVENT_VOL
    assert risk.intents[0].option_net_premium == 798


def test_event_evidence_expiring_after_selection_never_writes_or_submits(world, tmp_path, monkeypatch):
    manager, risk = desk_manager(world, tmp_path, families=("long_straddle",))
    _seed_event_straddle(world)
    now = world.clock.now()
    deadline = now + timedelta(minutes=5)
    (idea,) = _build_idea(world, deadline, _observed_event(now))
    real_gate = manager._gate
    visits = 0

    async def gate(purpose):
        nonlocal visits
        visits += 1
        if visits == 2:
            world.clock.set(idea.expires_at)
        return await real_gate(purpose)

    monkeypatch.setattr(manager, "_gate", gate)
    out = run(manager.evaluate_idea(idea, deadline=deadline))
    assert risk.intents and out.reason == "event_move_unavailable"
    assert not manager.live() and not world.orders_sent()


def test_f_rejects_wrong_release_stale_market_and_stale_history(world):
    now = world.clock.now()
    assert _observed_event(now, symbol="ZZZ") is None
    assert _observed_event(now, confirmed_tod="bmo") is None
    assert _observed_event(now, verified_delay_seconds=900) is None
    event = _observed_event(now)
    assert event is not None
    expiry = now + timedelta(minutes=10)
    for ev_ref, age in (("implied_evidence", timedelta(seconds=121)), ("history_evidence", timedelta(days=3))):
        old = replace(getattr(event, ev_ref), observed_at=now - age, expires_at=expiry)
        assert _build_idea(world, expiry, replace(event, **{ev_ref: old})) == ()
