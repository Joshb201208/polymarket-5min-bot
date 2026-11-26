"""Slice A §9: OptionsManager V2 desk engine against FakeAlpaca via the real client.

Synthetic shapes only. The risk layer is a capturing stand-in that returns B's
OptionOrderRisk, so these tests prove A's plumbing (flags, typed intent fields,
write-ahead reservation, signed mleg orders, payoff max loss, V2 exits and the
stress readout); B's own suite proves the admission rules.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest

from stock_agent.options_book import StructState
from stock_agent.options_structs import QuoteGrade
from stock_agent.options_desk_engine import DeskHooks
from stock_agent.options_desk_risk import OptionOrderRisk
from stock_agent.options_desk_schedule import CapitalLock
from stock_agent.options_families import Family, Role, Stage, View
from stock_agent.options_ideas import DeskIdea, EntryProof, IdeaSource, ProofKind
from stock_agent.options_policy import ExitReason
from stock_agent.risk_manager import RiskVerdict
from tests.fakes import occ_symbol
from tests.options_support import EXP, make_manager
from tests.options_support import set_capabilities

P95 = occ_symbol("AAA", EXP, "put", 95)
P90 = occ_symbol("AAA", EXP, "put", 90)


def run(coro):
    return asyncio.run(coro)


@dataclass
class DeskRisk:
    ok: bool = True
    reasons: tuple = ()
    intents: list = field(default_factory=list)
    controls: list = field(default_factory=list)
    stress: tuple = ()

    def evaluate_trade(self, snapshot, intent, *, now=None, controls=None):
        self.intents.append(intent)
        self.controls.append(controls)
        worst = abs(intent.option_worst_net_premium or 0)
        risk = OptionOrderRisk(D(500) - worst + D(5), D(5), D(500), D(500) - worst, D(0), D(9500))
        return RiskVerdict(self.ok, self.reasons, option_order_risk=risk if self.ok else None)

    def desk_stress_status(self, snapshot, *, controls, now=None):
        self.controls.append(controls)
        return self.stress


def seed_put_pair(world, short=(2.20, 2.21), wing=(1.10, 1.11)):
    a = world.alpaca
    world.price("AAA", 100.0, spread=0.02)
    for k, (b, ask), d in ((95, short, -0.22), (90, wing, -0.12)):
        a.add_option_contract("AAA", EXP, "put", k, open_interest=1000)
        sym = occ_symbol("AAA", EXP, "put", k)
        a.set_option_quote(sym, b, ask)
        a.set_option_greeks(sym, d, 0.3)


def orats(sym, quotes, now):
    """Stands in for E's ORATS overlay: same quotes, greeks marked as ORATS."""
    return {k: replace(q, greeks_source="orats") for k, q in quotes.items()}, None


def idea(now, **kw):
    proof = EntryProof(ProofKind.VOL_RICH, 1, "AAA", View.BULLISH, (Family.PUT_CREDIT_SPREAD,),
                       {"policy_preview": True, "conflict_clear": True, "typed_authority": True}, ("synthetic",), now - timedelta(minutes=1), now + timedelta(minutes=30))
    base = dict(idea_id="i1", source=IdeaSource.ORATS_SCAN, underlying="AAA", role=Role.INCOME, proof=proof,
                score=1.0, nominated_at=now, expires_at=now + timedelta(minutes=20),
                family_hint=Family.PUT_CREDIT_SPREAD)
    base.update(kw)
    return DeskIdea(**base)


def desk_manager(world, tmp_path, *, risk=None, hooks=None, **settings):
    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_put_pair(world)
    risk = risk or DeskRisk()
    hooks = hooks or DeskHooks(context=lambda now: "ctx", vol=orats, earnings=lambda s: (True, None),
                               dividends=lambda s: ())
    base = dict(engine_v2=True, desk_enabled=True, families=("put_credit_spread", "long_call"))
    base.update(settings)
    m = make_manager(world, tmp_path, risk=risk, **base)
    m._desk = hooks
    return m, risk


def test_flags_off_never_touch_the_broker(world, tmp_path):
    m, risk = desk_manager(world, tmp_path, desk_enabled=False)
    before = len(world.orders_sent())
    out = run(m.evaluate_idea(idea(world.clock.now()), deadline=world.clock.now() + timedelta(seconds=10)))
    assert not out.opened and out.reason == "options desk disabled" and not risk.intents
    assert len(world.orders_sent()) == before
    m2, _ = desk_manager(world, tmp_path, engine_v2=False)
    assert run(m2.evaluate_idea(idea(world.clock.now()), deadline=world.clock.now() + timedelta(seconds=10))).reason \
        == "options desk disabled"


def test_put_credit_spread_opens_one_probation_lot_with_signed_credit(world, tmp_path):
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert out.opened, out.reason
    intent = risk.intents[0]
    assert intent.qty == 1 and intent.option_family == "put_credit_spread" and intent.option_stage == "probation"
    assert intent.option_net_premium < 0 and intent.option_cash_debit == 0
    assert intent.option_worst_net_premium >= intent.option_net_premium  # worst rung = least credit
    assert intent.option_quote_grade == "indicative" and intent.option_idea_source == "orats_scan"
    assert {s.contract for s in intent.option_stress_legs} == {P95, P90}
    assert all(s.quote_at is not None and s.spot_at is not None for s in intent.option_stress_legs)
    assert intent.option_earnings_known and intent.option_entry_proof.kind == ProofKind.VOL_RICH
    assert risk.controls[0].options_desk == "ctx"
    post = [r.json for r in world.orders_sent() if r.json and r.json.get("order_class") == "mleg"][-1]
    assert float(post["limit_price"]) < 0  # mleg credit is sent negative
    assert {leg["position_intent"] for leg in post["legs"]} == {"sell_to_open", "buy_to_open"}
    st = m.get(out.opened)
    assert st.st is StructState.OPEN and st.family == "put_credit_spread" and st.net_open_ps < 0
    assert st.max_loss == pytest.approx((5 + st.net_open_ps) * 100)  # width less credit, not debit x 100
    assert st.reservation["options_bp"] == 500 and st.policy_version == "fam/put_credit_spread@1"


def test_write_ahead_commitment_carries_b_reserves_while_pending(world, tmp_path):
    m, risk = desk_manager(world, tmp_path)
    seen = {}
    orig = m.broker.submit_raw_order

    async def spy(body):
        seen["c"] = m.commitments()
        return await orig(body)

    m.broker.submit_raw_order = spy
    now = world.clock.now()
    run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    (c,) = seen["c"]
    assert c.options_bp_reserved == D(500) and c.cash_reserved == D(5)


def test_production_context_prefetch_is_unlocked_and_reuses_exact_snapshot(world, tmp_path):
    lock = CapitalLock()
    calls = []

    class Risk(DeskRisk):
        def evaluate_trade(self, snapshot, intent, *, now=None, controls=None):
            assert controls.options_desk is snapshot and lock.locked()
            return super().evaluate_trade(snapshot, intent, now=now, controls=controls)

        def desk_stress_status(self, snapshot, *, controls, now=None):
            assert controls.options_desk is snapshot
            return super().desk_stress_status(snapshot, controls=controls, now=now)

    async def prepare(now, *, exclude=None):
        assert not lock.locked()
        calls.append(("prepare", exclude))
        return exclude, now

    def context(now, *, snapshot, prepared, exclude=None, observe=True):
        assert lock.locked() == observe
        assert prepared[0] == exclude and prepared[1] <= now
        calls.append(("context", exclude))
        return snapshot

    hooks = DeskHooks(context=context, prepare=prepare, vol=orats, earnings=lambda s: (True, None))
    m, _ = desk_manager(world, tmp_path, risk=Risk(), hooks=hooks)
    m._capital_lock = lock
    original_submit = m.broker.submit_raw_order
    attempts = []

    async def submit(body):
        attempts.append(body)
        return await original_submit(body)

    async def wait(order):
        if order.status != "filled":
            await m.broker.cancel_order(order.id)
            return await m.broker.get_order(order.id)
        return order

    m.broker.submit_raw_order = submit
    m._wait_or_cancel = wait
    now = world.clock.now()
    seed_put_pair(world, short=(2.20, 2.22), wing=(1.09, 1.11))
    outcome = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert calls[:2] == [("prepare", None), ("context", None)], outcome.reason
    assert len(attempts) >= 2, outcome.reason
    excluded = calls[2][1]
    assert excluded and calls[2:4] == [("prepare", excluded), ("context", excluded)]
    readout = run(m.refresh_desk_stress(reason="broker_stock_fill"))
    assert not readout.breached
    assert calls[-2:] == [("prepare", None), ("context", None)]


def test_risk_refusal_and_stress_breach_send_nothing(world, tmp_path):
    m, _ = desk_manager(world, tmp_path, risk=DeskRisk(ok=False, reasons=("desk_risk_context_missing",)))
    now = world.clock.now()
    before = len(world.orders_sent())
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert not out.opened and "desk_risk_context_missing" in out.reason and len(world.orders_sent()) == before
    m2, risk2 = desk_manager(world, tmp_path, risk=DeskRisk(stress=("account_stress_index",)))
    status = run(m2.refresh_desk_stress(reason="broker_stock_fill"))
    assert status.breached and any("only stress-reducing hedges" in x for x in m2.brief_lines())
    out = run(m2.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert not out.opened and "desk stress over limit" in out.reason
    risk2.stress = ()
    assert not run(m2.refresh_desk_stress(reason="broker_stock_fill")).breached


def test_idea_gates_flow_alone_expired_paused_and_deadline(world, tmp_path):
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    dl = now + timedelta(seconds=10)
    assert run(m.evaluate_idea(idea(now, source=IdeaSource.UW_FLOW), deadline=dl)).reason == "idea: flow_without_news"
    assert run(m.evaluate_idea(idea(now), deadline=now)).reason == "idea deadline passed"
    assert run(m.evaluate_idea(idea(now, expires_at=now), deadline=dl)).reason == "idea: idea_expired"
    m._desk = replace(m._desk, stage_of=lambda f: Stage.PAUSED)
    assert run(m.evaluate_idea(idea(now), deadline=dl)).reason == "no openable family for this idea"
    assert not risk.intents


def test_credit_needs_orats_greeks(world, tmp_path):
    m, risk = desk_manager(world, tmp_path, hooks=DeskHooks(context=lambda now: "ctx", earnings=lambda s: (True, None)))
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert out.reason == "select: needs_greeks" and not risk.intents


def test_v2_credit_exit_buys_back_at_half_credit_with_debit_limit(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    st = m.get(out.opened)
    credit = -st.net_open_ps
    # spread decays: buyback cost well under half the credit
    world.alpaca.set_option_quote(P95, 0.60, 0.61)
    world.alpaca.set_option_quote(P90, 0.30, 0.31)
    world.clock.advance(minutes=30)
    assert run(m._exit_due_v2(st, world.clock.now())) is ExitReason.PROFIT_TARGET
    res = run(m.monitor())
    assert res.exits and res.exits[0][1] == "profit_target", res
    post = [r.json for r in world.orders_sent() if r.json and r.json.get("order_class") == "mleg"][-1]
    assert float(post["limit_price"]) > 0  # buying back a credit spread is a debit
    st = m.get(out.opened)
    assert st.st is StructState.CLOSED and st.realized_pnl > 0 and st.realized_pnl < credit * 100


def test_v2_credit_stop_loss_both_signs(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    st = m.get(out.opened)
    world.alpaca.set_option_quote(P95, 4.40, 4.41)
    world.alpaca.set_option_quote(P90, 1.80, 1.81)
    world.clock.advance(minutes=30)
    assert run(m._exit_due_v2(st, world.clock.now())) is ExitReason.LOSS_LIMIT


def test_legacy_family_idea_goes_through_v2_admission(world, tmp_path):
    """Legacy families named by an idea never bypass V2 admission (grade, R3/stress, source, 1 lot)."""
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    a = world.alpaca
    for k in (100, 105):
        a.add_option_contract("AAA", EXP, "call", k, open_interest=1000)
        sym = occ_symbol("AAA", EXP, "call", k)
        a.set_option_quote(sym, 3.00 if k == 100 else 1.00, 3.05 if k == 100 else 1.04)
        a.set_option_greeks(sym, 0.5 if k == 100 else 0.3, 0.3)
    called = []

    async def fake_try_open(c, now):  # must never run for desk ideas
        called.append(c)

    m._try_open = fake_try_open
    p = EntryProof(ProofKind.EQUITY_THESIS, 1, "AAA", View.BULLISH, (Family.LONG_CALL,),
                   {"policy_preview": True, "conflict_clear": True, "typed_authority": True},
                   ("thesis:t1",), now - timedelta(minutes=1), now + timedelta(minutes=30), thesis_id="t1",
                   effective_conviction=9)
    out = run(m.evaluate_idea(idea(now, proof=p, family_hint=Family.LONG_CALL, role=Role.DIRECTIONAL,
                                   source=IdeaSource.EQUITY_RESEARCH), deadline=now + timedelta(seconds=10)))
    assert not called
    assert out.opened, out.reason
    intent = risk.intents[0]
    assert intent.option_family == "long_call" and intent.qty == 1 and intent.option_quote_grade == "indicative"
    assert intent.option_idea_source == "equity_research" and risk.controls[0].options_desk == "ctx"


def test_preview_prices_without_orders(world, tmp_path):
    m, risk = desk_manager(world, tmp_path)
    before = len(world.orders_sent())
    sel = run(m.preview("AAA", "put_credit_spread", "bullish"))
    assert getattr(sel, "legs", None) and len(world.orders_sent()) == before and not risk.intents


def test_one_overlay_plus_one_directional_per_underlying(world, tmp_path):
    m, _ = desk_manager(world, tmp_path)
    now = world.clock.now()
    assert run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10))).opened
    assert m._role_conflict("AAA", Role.DIRECTIONAL) and m._role_conflict("AAA", Role.INCOME)
    assert m._role_conflict("AAA", Role.HEDGE) is None
    assert isinstance(datetime.now(), datetime)


def test_uw_flow_idea_in_f_format_opens_one_probation_lot(world, tmp_path):
    """F's real UW output: independent VOL_RICH authority plus material_news/flow_plus_news."""
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    base = idea(now)
    preds = dict(base.proof.predicates, material_news=True, flow_plus_news=True)
    uw = replace(base, source=IdeaSource.UW_FLOW, proof=replace(base.proof, predicates=preds))
    out = run(m.evaluate_idea(uw, deadline=now + timedelta(seconds=10)))
    assert out.opened, out.reason
    intent = risk.intents[0]
    assert intent.qty == 1 and intent.option_idea_source == "uw_flow" and intent.option_stage == "probation"
    # the same idea without the news corroboration never reaches B
    m2, risk2 = desk_manager(world, tmp_path / "b")
    flow_only = replace(uw, proof=replace(base.proof, predicates=dict(base.proof.predicates, flow_plus_news=True)))
    assert run(m2.evaluate_idea(flow_only, deadline=now + timedelta(seconds=10))).reason == "idea: flow_without_news"
    assert not risk2.intents


def test_desk_opened_legacy_family_close_records_its_own_quote_defect_a03(world, tmp_path):
    """DEFECT-A-03: a desk long call closes through the legacy _close path; the exit must
    record its own leg quote, grade and broker-proved fills, or R6 can never score it."""
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    a = world.alpaca
    for k in (100, 105):
        a.add_option_contract("AAA", EXP, "call", k, open_interest=1000)
        sym = occ_symbol("AAA", EXP, "call", k)
        a.set_option_quote(sym, 3.00 if k == 100 else 1.00, 3.05 if k == 100 else 1.04)
        a.set_option_greeks(sym, 0.5 if k == 100 else 0.3, 0.3)
    p = EntryProof(ProofKind.EQUITY_THESIS, 1, "AAA", View.BULLISH, (Family.LONG_CALL,),
                   {"policy_preview": True, "conflict_clear": True, "typed_authority": True},
                   ("thesis:t1",), now - timedelta(minutes=1), now + timedelta(minutes=30), thesis_id="t1",
                   effective_conviction=9)
    out = run(m.evaluate_idea(idea(now, proof=p, family_hint=Family.LONG_CALL, role=Role.DIRECTIONAL,
                                   source=IdeaSource.EQUITY_RESEARCH), deadline=now + timedelta(seconds=10)))
    assert out.opened, out.reason
    st = m.get(out.opened)
    assert not m.is_v2(st)  # the legacy exit path
    st.close_attempts = 1
    real_quotes = m._quotes

    async def opra_quotes(symbols):  # L: an OPRA-entitled feed grades each quote realtime
        return {k: replace(q, grade=QuoteGrade.REALTIME) for k, q in (await real_quotes(symbols)).items()}

    m._quotes = opra_quotes
    run(m._close(st, ExitReason.TIME_EXIT, world.clock.now()))
    assert st.st is StructState.CLOSED, st.notes
    assert st.close_client_id in st.order_quotes and st.order_quotes[st.close_client_id]
    assert st.order_grades[st.close_client_id] == "realtime"  # the exit's own quote grade, not a static hook
    closes = [f for f in st.leg_fills if f["purpose"] == "close"]
    assert closes and {f["proof"] for f in closes} == {"activity"}


def test_stage_change_while_pricing_refuses_inside_the_capital_lock(world, tmp_path):
    """G: a PAUSE/CUT persisted while a scan is pricing must not be bypassed."""
    m, risk = desk_manager(world, tmp_path)
    paused = {"on": False}
    m._desk = replace(m._desk, stage_of=lambda f: Stage.PAUSED if paused["on"] else Stage.PROBATION)
    real = m._prepare_desk_risk

    async def prepare(**kw):  # telemetry persists a PAUSE while this scan is between pricing and lock
        paused["on"] = True
        return await real(**kw)

    m._prepare_desk_risk = prepare
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert not out.opened and out.reason == "family stage changed while pricing" and not risk.intents


def test_stage_change_between_ladder_rungs_refuses_the_reprice(world, tmp_path):
    """G: a PAUSE/CUT persisted while rung 1 rests must stop rung 2 (no superseded-stage order)."""
    m, risk = desk_manager(world, tmp_path)
    real_v2 = m._v2_submit

    async def two_rungs(st, sel, *a, **k):  # a second, less greedy rung to reprice into
        return await real_v2(st, replace(sel, ladder_ps=(sel.ladder_ps[0], round(sel.ladder_ps[0] + 0.01, 2))), *a, **k)

    m._v2_submit = two_rungs
    paused = {"on": False}
    m._desk = replace(m._desk, stage_of=lambda f: Stage.PAUSED if paused["on"] else Stage.PROBATION)
    real_submit, sent = m.broker.submit_raw_order, []

    async def submit(body):
        sent.append(body)
        if len(sent) == 1:  # rung 1 demands 20x the credit, so it rests unfilled
            body = {**body, "limit_price": f"{float(body['limit_price']) * 20:.2f}"}
        return await real_submit(body)

    async def wait_or_cancel(order):
        await m.broker.cancel_order(order.id)
        paused["on"] = True  # telemetry certifies a breach while rung 1 was working
        return await m.broker.wait_terminal(order.id, timeout_s=5, poll_s=0.01)

    m.broker.submit_raw_order, m._wait_or_cancel = submit, wait_or_cancel
    now = world.clock.now()
    out = run(m.evaluate_idea(idea(now), deadline=now + timedelta(seconds=10)))
    assert not out.opened and len(sent) == 1, (out, len(sent))
    st = next(s for s in m.structures if s.underlying == "AAA")
    assert st.st is StructState.VOID and any("family stage changed while repricing" in n for n in st.notes), st.notes


def test_live_v1_urgent_close_is_a_bounded_limit_never_market(world, tmp_path):
    """Lead ruling: on a live account the legacy (v1) urgent/expiry exit is a sell limit, never market."""
    m, risk = desk_manager(world, tmp_path)
    now = world.clock.now()
    a = world.alpaca
    for k in (100, 105):
        a.add_option_contract("AAA", EXP, "call", k, open_interest=1000)
        sym = occ_symbol("AAA", EXP, "call", k)
        a.set_option_quote(sym, 3.00 if k == 100 else 1.00, 3.05 if k == 100 else 1.04)
        a.set_option_greeks(sym, 0.5 if k == 100 else 0.3, 0.3)
    p = EntryProof(ProofKind.EQUITY_THESIS, 1, "AAA", View.BULLISH, (Family.LONG_CALL,),
                   {"policy_preview": True, "conflict_clear": True, "typed_authority": True},
                   ("thesis:t1",), now - timedelta(minutes=1), now + timedelta(minutes=30), thesis_id="t1",
                   effective_conviction=9)
    out = run(m.evaluate_idea(idea(now, proof=p, family_hint=Family.LONG_CALL, role=Role.DIRECTIONAL,
                                   source=IdeaSource.EQUITY_RESEARCH), deadline=now + timedelta(seconds=10)))
    assert out.opened, out.reason
    st = m.get(out.opened)
    assert not m.is_v2(st)
    set_capabilities(m.broker, SimpleNamespace(name="ibkr", market_orders_for_options=False))
    st.close_attempts = 2  # urgent: the paper path would sell at market
    run(m._close(st, ExitReason.TIME_EXIT, world.clock.now()))
    closes = [r.json for r in world.orders_sent() if isinstance(r.json, dict)
              and str(r.json.get("client_order_id", "")).startswith("sa-opt-close-")]
    assert closes and all(b["type"] == "limit" for b in closes), closes
    assert st.st is StructState.CLOSED, st.notes
    # master 55f798d: the legacy close is limit-only on every account, so no market rung
    # ever needs the bounded-exit substitute (and its alert) here
    assert not any(t.startswith("Options exit bounded") for _, t, _ in m.alerts.sent)
