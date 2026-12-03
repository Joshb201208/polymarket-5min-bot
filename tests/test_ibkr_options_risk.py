"""Synthetic I30 policy and admission boundaries."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.ibkr_options_risk import IbkrTier, TierAnchor, advance_tier, enabled, tier_policy
from stock_agent.margin_capacity import MarginCapacity, MarginRegime
from stock_agent.options_desk_risk import (
    STANDARD_PROFILE,
    BrakeState,
    Greeks,
    PackageRisk,
    observe_brake,
    package_reasons,
    tier_concentration,
)
from stock_agent.options_desk_stress import StressLeg, StressScenario, _package_stress, stress_grid
from tests.test_options_desk_risk import NOW as DESK_NOW
from tests.test_options_desk_risk import account, desk_fixture, manager

NOW = datetime(2026, 11, 24, 14, 30, tzinfo=timezone.utc)
EQUITY = D(10_000)
ZERO = Greeks(*(D(0),) * 4)
EXP = date(2026, 12, 11)
SMALL = tier_policy(SimpleNamespace(), IbkrTier.SMALL)


def step(prior=None, *, day=0, equity=EQUITY, missing=False):
    time = NOW + timedelta(days=day)
    previous = time.date() - timedelta(days=2 if missing else 1)
    return advance_tier(prior, session=time.date(), previous=previous, source_at=time, equity=D(equity))


def test_tier_boundaries_first_write_no_intraday_scale_and_five_contiguous_valid_starts():
    small = step()
    assert small.tier is IbkrTier.SMALL and TierAnchor.from_record(small.to_record()) == small
    assert step(small, equity=100_000) is small
    assert small.budget_equity(D(11_000)) == EQUITY and small.budget_equity(D(9_000)) == D(9_000)
    mid = step(small, day=1, equity=25_000)
    assert mid.tier is IbkrTier.MID
    assert step(mid, day=2, equity=100_000).tier is IbkrTier.STANDARD
    prior = step(mid, day=2, equity=22_500)
    assert prior.below == 0
    for day in range(3, 6):
        prior = step(prior, day=day, equity=22_499)
    assert prior.below == 3 and prior.tier is IbkrTier.MID
    prior = step(prior, day=7, equity=22_499)
    assert prior.below == 1
    for day in range(8, 12):
        prior = step(prior, day=day, equity=22_499)
    assert prior.tier is IbkrTier.SMALL and prior.below == 0


def test_tier_config_is_ibkr_only_and_brakes_are_4_8_12():
    assert not enabled(SimpleNamespace(BROKER="alpaca", IBKR_OPTIONS_RISK_PROFILE="bad"))
    assert enabled(SimpleNamespace(BROKER="ibkr"))
    assert (SMALL.daily_latch, SMALL.rolling_probation, SMALL.rolling_pause) == (D(".04"), D(".08"), D(".12"))
    for fields in ({"IBKR_OPTIONS_SMALL_MAX_SLOTS": 13}, {"IBKR_OPTIONS_XSP_MAX_SAME_BIAS": True},
                   {"IBKR_OPTIONS_SMALL_ROLLING_PAUSE_PCT": ".08"}, {"IBKR_OPTIONS_SMALL_MAX_OPEN_LOSS_PCT": ".08"}):
        with pytest.raises(ValueError):
            tier_policy(SimpleNamespace(**fields), IbkrTier.SMALL)


def test_five_percent_tail_latches_session_and_persists_rolling_brakes():
    profile = SMALL.brake_profile(STANDARD_PROFILE)
    first = observe_brake(BrakeState(), session=0, pnl=D(-500), equity=EQUITY, closing=True, profile=profile)
    assert first.reasons == ("desk_session_loss",)
    second = observe_brake(first.state, session=1, pnl=D(-300), equity=EQUITY, closing=True, profile=profile)
    assert not second.reasons and second.probation_only
    third = observe_brake(second.state, session=2, pnl=D(-400), equity=EQUITY, profile=profile)
    assert third.reasons == ("desk_session_loss", "desk_rolling_pause")
    assert third.state.pause_through == 7


def risk(package_id, *, symbol="XSP", loss=500, expiry=EXP, right="put", verified=True, short=True, delta=None):
    risk_legs = (
        StressLeg(f"{package_id}-short", symbol, symbol, expiry, right, D(600), D(590), -1 if short else 1,
                  D(14), D(15), D(".25"), xsp_settlement_verified=verified),
        StressLeg(f"{package_id}-long", symbol, symbol, expiry, right, D(595), D(590), 1,
                  D(11), D(12), D(".25"), xsp_settlement_verified=verified),
    )
    delta = {"put": 100, "call": -100}[right] if delta is None else delta
    return PackageRisk(package_id, symbol, "Broad Index ETF", (expiry,), D(loss), replace(ZERO, delta=D(delta)),
                       stress_legs=risk_legs, net_credit=short)


def admit(row, *, portfolio=(), session_risk=0, session_count=0, lots=1):
    return package_reasons(candidate=row, portfolio=portfolio, equity=EQUITY, lots=lots, family_limit=D(".02"),
                           probation=True, all_families_probation=True, session_risk=D(session_risk),
                           session_count=session_count, tier=SMALL, as_of=NOW.date())


def test_verified_native_xsp_caps_not_confused_with_admission_or_legacy_limits():
    xsp = risk("a", loss=500)
    assert admit(xsp, session_risk=500, session_count=3) == ()
    assert admit(replace(xsp, max_loss=D("500.01"))) == ("desk_trade_loss",)
    assert "desk_trade_loss" in admit(risk("unverified", loss=420, verified=False))
    assert "desk_trade_loss" in admit(risk("debit", loss=420, short=False))
    assert admit(xsp, session_risk=501, session_count=4, lots=2) == (
        "desk_probation_lots", "desk_session_new_risk", "desk_session_new_count",
    )


def test_gross_concentration_charges_same_direction_and_expiry_but_never_nets_opposite_bias():
    first = risk("a", loss=500)
    next_ = risk("b", loss=500, right="call")
    third = risk("c", loss=500)
    reasons = tier_concentration((first, next_, third), EQUITY, SMALL, NOW.date())
    assert "ibkr_xsp_expiry_week" in reasons
    assert "ibkr_xsp_same_bias" not in reasons
    assert "ibkr_directional_cluster" not in reasons
    same = risk("d", loss=500, expiry=EXP + timedelta(days=7))
    reasons = tier_concentration((first, third, same), EQUITY, SMALL, NOW.date())
    assert {"ibkr_xsp_same_bias", "ibkr_directional_cluster"} <= set(reasons)
    large = replace(same, greeks=replace(ZERO, delta=D(10_001)), max_loss=D(501))
    reasons = tier_concentration((first, next_, large), EQUITY, SMALL, NOW.date())
    assert {"ibkr_xsp_concentration", "ibkr_xsp_delta"} <= set(reasons)


def test_i30_charges_held_certificate_even_after_more_favorable_execution():
    held = replace(risk("held", loss=250), certified_loss=D("500.01"))
    candidate = risk("next", loss=500, right="call")
    assert held.certified_open_loss == D("500.01")
    assert admit(candidate, portfolio=(held,)) == ("ibkr_xsp_expiry_week",)
    assert admit(candidate, portfolio=(replace(held, certified_loss=D(500)),)) == ()


def test_exact_settlement_removes_delivery_simulation_but_not_stress_and_is_not_ticker_based():
    package = risk("cash")
    scenario = StressScenario("index", None, D("-.07"), D(".10"), NOW.date())
    _, cash_delivery = _package_stress(package.stress_legs, scenario, NOW.date())
    _, physical_delivery = _package_stress(tuple(replace(x, xsp_settlement_verified=False)
                                               for x in package.stress_legs), scenario, NOW.date())
    assert cash_delivery == 0 and physical_delivery > 0
    assert {row.price_move for row in stress_grid(set(), NOW.date(), NOW.date() + timedelta(days=1),
                                                 two_sided_index=True) if row.kind == "index"} == {
        D("-.07"), D(".07"),
    }


def test_final_risk_gate_requires_session_anchor_and_stop_and_keeps_physical_shorts_dark():
    mgr = manager(mode="LIVE")
    object.__setattr__(mgr.config, "BROKER", "ibkr")
    cap = MarginCapacity(
        DESK_NOW, "USD", MarginRegime.REG_T, EQUITY, buying_power=D(9_000), equity_with_loan=EQUITY,
        initial_margin=D(0), maintenance_margin=D(0), available=D(9_000), excess=EQUITY,
        full_initial_margin=D(0), full_maintenance_margin=D(0), full_available=D(9_000), full_excess=EQUITY,
        lookahead_initial_margin=D(0), lookahead_maintenance_margin=D(0), lookahead_available=D(9_000),
        lookahead_excess=EQUITY, lookahead_next_change=DESK_NOW + timedelta(hours=4),
        sma=EQUITY, cushion=D(1), day_trades_remaining=-1, ready=True, currency_state="none",
    )
    book = replace(account(), equity=EQUITY, cash=D(5_000), margin_capacity=cap)
    long, controls = desk_fixture(credit=False)
    assert mgr.evaluate_trade(book, long, controls=controls).reasons == ("ibkr_session_tier_unproved",)
    context = controls.options_desk
    anchor = TierAnchor(context.as_of, DESK_NOW, EQUITY, IbkrTier.SMALL)
    controls = replace(controls, options_desk=replace(context, tier_anchor=anchor))
    assert mgr.evaluate_trade(book, long, controls=controls).reasons == ("ibkr_planned_stop_loss",)
    long = replace(long, option_planned_stop_loss=D(175))
    baseline = mgr.evaluate_trade(book, long, controls=controls)
    assert baseline.option_order_risk is not None
    assert mgr.evaluate_trade(book, replace(long, option_friction_ratio=D(".75")), controls=controls) == baseline
    credit, _ = desk_fixture()
    assert mgr.evaluate_trade(book, credit, controls=controls).reasons == ("ibkr_physical_delivery_unproved",)
