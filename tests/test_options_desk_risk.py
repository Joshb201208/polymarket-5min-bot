from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.config import Config
from stock_agent.ledger import BookSnapshot, OpenOrder
from stock_agent.options_desk_risk import (
    SMALL_PROFILE,
    STANDARD_PROFILE,
    BrakeState,
    DeskRiskContext,
    Greeks,
    PackageRisk,
    RiskProfile,
    greek_reasons,
    observe_brake,
    option_order_costs,
    package_reasons,
    risk_profile_from_config,
)
from stock_agent.options_desk_stress import (
    Dividend,
    StressLeg,
    StressStock,
    american_mark,
    infer_iv,
    stress_grid,
    stress_reasons,
)
from stock_agent.risk_manager import DrawdownState, OptionCommitment, RiskControls, RiskManager, TradeIntent, TradeKind

EQUITY = D("122000")
ZERO_GREEKS = Greeks(D(0), D(0), D(0), D(0))
EXPIRY = date(2026, 12, 18)


def package(id_, loss="1000", *, issuer="Issuer", sector="Energy", **kwargs):
    return PackageRisk(str(id_), issuer, sector, (EXPIRY,), D(loss), ZERO_GREEKS, **kwargs)


def evaluate(candidate, portfolio=(), **kwargs):
    defaults = dict(lots=1, family_limit=D(".0175"), probation=False, all_families_probation=False,
                    session_risk=D(0), session_count=0, settled_assignment_cash=D("70000"))
    return package_reasons(candidate=candidate, portfolio=portfolio, equity=kwargs.pop("equity", EQUITY),
                           **(defaults | kwargs))


def test_r3_profiles_and_exact_tightening():
    assert (STANDARD_PROFILE.total_loss, STANDARD_PROFILE.structures, STANDARD_PROFILE.session_risk) == (
        D(".20"), 20, D(".04"),
    )
    assert (SMALL_PROFILE.structures, SMALL_PROFILE.session_count, SMALL_PROFILE.promoted_trade) == (
        8, 3, D(".015"),
    )
    assert STANDARD_PROFILE.tightened({"structures": "12", "total_loss": ".19"}).structures == 12
    assert STANDARD_PROFILE.tightened({"structures": 12, "total_loss": ".19"}).total_loss == D(".19")


@pytest.mark.parametrize("override", [
    {"structures": 21}, {"session_count": 7}, {"total_loss": ".201"}, {"issuer": ".04"},
    {"probation_trade": ".0101"}, {"promoted_trade": ".025"}, {"structures": "1.2"},
    {"structures": True}, {"issuer": "NaN"}, {"sector": 0}, {"unknown": 1},
])
def test_environment_cannot_loosen_default_or_supply_invalid_limit(override):
    with pytest.raises((ValueError, ArithmeticError)):
        STANDARD_PROFILE.tightened(override)


@pytest.mark.parametrize("override", [
    {"total_loss": D(".2501")}, {"structures": 25}, {"promoted_trade": D(".0301")},
    {"session_risk": D(".0501")}, {"session_count": 9}, {"rolling_pause": D(".03")},
])
def test_hard_ceilings_survive_direct_construction(override):
    with pytest.raises(ValueError):
        RiskProfile(**override)


def test_probation_one_lot_and_exact_risk():
    assert evaluate(package(1, "1220"), probation=True) == ()
    assert evaluate(package(1, "1220.01"), probation=True) == ("desk_trade_loss",)
    assert evaluate(package(1), lots=2, probation=True) == ("desk_probation_lots",)
    assert evaluate(package(1, "2135")) == ()


def test_small_profile_uses_eight_slots_three_new_and_15_bps_hundreds():
    positions = tuple(package(i, "10", issuer=str(i)) for i in range(8))
    reasons = evaluate(package("new", "375.01", issuer="new"), positions, equity=D(25000),
                       session_count=3, profile=SMALL_PROFILE)
    assert reasons == ("desk_trade_loss", "desk_structure_count", "desk_session_new_count")
    assert evaluate(package("new", "375"), equity=D(25000), profile=SMALL_PROFILE) == ()


def test_session_limits_include_candidate_and_three_when_every_family_is_on_probation():
    assert evaluate(package(1), session_count=2, session_risk=D(3880), all_families_probation=True) == ()
    assert evaluate(package(1), session_count=3, session_risk=D("3880.01"), all_families_probation=True) == (
        "desk_session_new_risk", "desk_session_new_count",
    )
    assert evaluate(package(1), session_count=5) == ()
    assert evaluate(package(1), session_count=6) == ("desk_session_new_count",)


def test_sector_issuer_and_iso_expiry_week_sum_distinct_pending_and_open_packages():
    rows = [package(1, "2660"), package(2, "3660", issuer="other"), package(3, "2240", issuer="third")]
    p = replace(package(4, "1200"), expirations=(date(2026, 12, 14), EXPIRY))
    assert evaluate(p, rows) == ("desk_issuer", "desk_sector")
    assert "desk_expiry_week" in evaluate(replace(p, max_loss=D("1200.01")), rows)
    with pytest.raises(ValueError, match="duplicate"):
        evaluate(p, [p])


def test_earnings_does_not_count_different_issuers_against_candidate_issuer():
    other = tuple(package(i, "1220", issuer=str(i), earnings_spanning=True, earnings_eligible=True) for i in range(3))
    p = package("earnings", "1220", earnings_spanning=True, earnings_eligible=True)
    assert evaluate(p, other) == ("desk_earnings_total",)
    assert evaluate(replace(p, earnings_eligible=False), other) == ("desk_earnings_ineligible", "desk_earnings_total")
    assert evaluate(p, [replace(p, structure_id="other")]) == ("desk_earnings_issuer",)


def test_assignment_limits_do_not_offset_short_legs_or_ignore_settled_cash():
    p = package(1, assignment=D(30500))
    assert evaluate(p, settled_assignment_cash=D(30500)) == ()
    assert evaluate(p, settled_assignment_cash=D("30499.99")) == ("desk_assignment_cash",)
    assert evaluate(replace(p, assignment=D("30500.01"))) == ("desk_assignment_issuer",)
    assert evaluate(p, [package(2, issuer="other", assignment=D("18300.01"))]) == ("desk_assignment_total",)


def test_gross_greeks_survive_cross_package_netting_and_ratios_are_scaled_exactly():
    high = Greeks(D(0), D(0), D(400), D(0))
    offset = Greeks(D(0), D(0), D(-400), D(0))
    assert greek_reasons((replace(package(1), greeks=high), replace(package(2), greeks=offset)), EQUITY) == (
        "desk_gross_vega",
    )
    same = replace(package(1), greeks=Greeks(D(24000), D(-600), D(0), D(0)))
    assert greek_reasons((same,), D(140000)) == ()
    assert greek_reasons((replace(same, greeks=Greeks(D("24000.01"), D("-600.01"), D(0), D(0))),),
                         D(140000)) == ("desk_issuer_delta", "desk_issuer_gamma")


def test_signed_contract_greeks_normalize_per_share_to_position():
    assert Greeks.position_leg(spot=D(100), contracts=-2, multiplier=100, delta=D(".5"), gamma=D(".02"),
                              vega_point=D(".12"), theta_day=D("-.04")) == Greeks(
        D(-10000), D(-50), D(-24), D(8),
    )


def test_session_brake_latches_at_equality_and_stays_even_after_same_day_recovery():
    session = observe_brake(BrakeState(), session=1, pnl=D(-2440), equity=EQUITY)
    assert session.reasons == ("desk_session_loss",)
    closer = observe_brake(session.state, session=1, pnl=D(100), equity=EQUITY, closing=True)
    assert closer.reasons == ("desk_session_loss",)
    assert observe_brake(closer.state, session=2, pnl=D(0), equity=EQUITY).reasons == ()


def test_rolling_brake_is_exact_and_counts_exchange_sessions():
    state = BrakeState()
    for session in range(1, 5):
        hit = observe_brake(state, session=session, pnl=D(-1708), equity=EQUITY, closing=True)
        state = hit.state
    assert hit.probation_only and not hit.reasons
    hit = observe_brake(state, session=5, pnl=D(-1708), equity=EQUITY, closing=True)
    assert hit.reasons == ("desk_rolling_pause",)
    assert hit.events == ("desk_rolling_pause_latched",)
    state = hit.state
    for session in range(6, 11):
        hit = observe_brake(state, session=session, pnl=D(0), equity=EQUITY, closing=True)
        assert hit.reasons == ("desk_rolling_pause",)
        state = hit.state
    released = observe_brake(state, session=11, pnl=D(0), equity=EQUITY, closing=True)
    assert released.probation_only and released.reasons == ()
    assert released.events == ("desk_rolling_pause_released",)
    assert observe_brake(released.state, session=13, pnl=D(0), equity=EQUITY).reasons == (
        "desk_pnl_history_unavailable",
    )


def test_brake_resume_uses_persisted_state_and_relatches_only_on_new_deeper_loss():
    first = observe_brake(BrakeState(), session=1, pnl=D(-8540), equity=EQUITY, closing=True)
    state = BrakeState.from_record(first.state.to_record())
    assert state == first.state
    for session in range(2, 7):
        state = observe_brake(state, session=session, pnl=D(0), equity=EQUITY, closing=True).state
    release = observe_brake(state, session=7, pnl=D(0), equity=EQUITY)
    assert release.events == ("desk_rolling_pause_released",)
    assert release.probation_only
    relatch = observe_brake(release.state, session=7, pnl=D("-0.01"), equity=EQUITY)
    assert relatch.events == ("desk_rolling_pause_latched",)
    assert relatch.reasons == ("desk_rolling_pause",)
    assert relatch.state.pause_through == 12
    with pytest.raises(ValueError):
        BrakeState.from_record(first.state.to_record() | {"last_observed": True})


def test_twenty_completed_or_current_sessions_once_even_when_closed_event_replays():
    state = BrakeState()
    for session in range(22):
        close = observe_brake(state, session=session, pnl=D(session), equity=EQUITY, closing=True)
        state = close.state
    assert state.last_rolling == sum(range(2, 22))
    assert len(state.closes) == 19
    duplicate = observe_brake(state, session=21, pnl=D(21), equity=EQUITY, closing=True)
    assert duplicate.state == state
    assert duplicate.events == ()
    assert observe_brake(state, session=22, pnl=D(22), equity=EQUITY).state.last_rolling == sum(range(3, 23))


def test_r3_config_profile_reader_does_not_apply_default_standard_limits_to_small_account():
    config = SimpleNamespace(OPTIONS_RISK_PROFILE="small", options_desk_risk_overrides=lambda: {
        "structures": 7, "pause_sessions": 6, "assignment_total": ".35",
    })
    profile = risk_profile_from_config(config)
    assert (profile.structures, profile.session_count, profile.pause_sessions, profile.assignment_total) == (
        7, 3, 6, D(".35"),
    )
    assert observe_brake(BrakeState(), session=1, pnl=D(-8540), equity=EQUITY,
                         profile=profile).state.pause_through == 7
    with pytest.raises(ValueError):
        risk_profile_from_config(SimpleNamespace(OPTIONS_RISK_PROFILE="small",
                                                 options_desk_risk_overrides=lambda: {"structures": 9}))


TODAY = date(2026, 11, 24)


def stress_leg(right="call", strike="100", *, contracts=1, **override):
    default = dict(contract="SYNTH", underlying="SYN", issuer="SYN", expiry=EXPIRY, right=right, spot=D(100),
                   strike=D(strike), contracts=contracts, bid=D(2), ask=D("2.10"), iv=D(".3"))
    return StressLeg(**(default | override))


def stress(candidate, *, existing=(), stocks=(), equity=EQUITY, maintenance=D(0), friction=D(0)):
    return stress_reasons(existing=existing, candidate=candidate, stocks=stocks, equity=equity,
                          maintenance=maintenance, as_of=TODAY, next_session=TODAY + timedelta(days=1),
                          friction=friction)


def test_stress_grid_is_symmetric_for_names_and_shocks_iv_in_both_directions_next_session():
    scenarios = stress_grid({"SYN"}, TODAY, TODAY + timedelta(days=3))
    assert len(scenarios) == 34
    assert {(x.price_move, x.iv_move) for x in scenarios if x.kind == "name"} == {
        (D(jump), D(vol)) for jump in ("-.20", "-.10", ".10", ".20") for vol in ("-.10", "0", ".10")
    }
    assert any(x.kind == "index" and x.spot_factor("SYN", D(10)) == D(".86") for x in scenarios)
    assert {x.at for x in scenarios} == {TODAY, TODAY + timedelta(days=3)}


def test_american_option_model_uses_known_discrete_dividends_and_intrinsic_at_expiry():
    call = stress_leg(dividends=())
    with_dividend = replace(call, dividends=(Dividend(TODAY + timedelta(days=8), D(2)),))
    assert american_mark(with_dividend, TODAY, D(100), D(".3")) < american_mark(call, TODAY, D(100), D(".3"))
    assert american_mark(call, EXPIRY, D(130), D(".4")) == D(30)
    assert american_mark(stress_leg("put"), EXPIRY, D(130), D(".4")) == D(0)


def test_one_leg_can_infer_risk_iv_but_missing_economic_quote_does_not_become_zero_risk():
    leg = stress_leg(iv=None)
    assert abs(american_mark(leg, TODAY, leg.spot, infer_iv(leg, TODAY)) - leg.midpoint) < D(".0001")
    with pytest.raises(ValueError, match="cannot infer"):
        infer_iv(replace(leg, strike=D(80)), TODAY)


def test_stress_reprices_cancelled_delta_straddle_and_counts_gross_delivery_against_maintenance():
    short_call = stress_leg(contracts=-3, contract="SYN-C")
    short_put = stress_leg("put", contracts=-3, contract="SYN-P")
    assert "desk_stress_name" in stress((short_call, short_put))
    assert "account_stress_maintenance" in stress((stress_leg(contracts=-1),), maintenance=D("97000"))
    assert "account_stress_maintenance" not in stress((stress_leg(),), maintenance=D("97000"))


def test_risk_reduction_improves_a_preexisting_name_stress_breach():
    shares = (StressStock("SYN", D(400), D(100)),)
    assert "account_stress_name" in stress((stress_leg(),), stocks=shares)
    assert "account_stress_name" not in stress((stress_leg("put"),), stocks=shares)


NOW = datetime(2026, 11, 24, 16, 30, tzinfo=timezone.utc)


def account(*, bp="10000", orders=(), maintenance="10000"):
    return BookSnapshot(
        NOW, "synthetic", EQUITY, D(70000), D(0), D(0), D(0), None, D(150000), (), (), orders, (),
        regt_buying_power=D(150000), options_buying_power=None if bp is None else D(bp),
        maintenance_margin=None if maintenance is None else D(maintenance),
    )


def short_order():
    return OpenOrder("broker-order", "client-order", "", "sell", "limit", D(1), D(0), D(1),
                     D("-1.20"), None, "day", "us_option", NOW, order_class="mleg")


def manager(*, desk=True, mode="PAPER"):
    config = Config()
    object.__setattr__(config, "OPTIONS_ENGINE_V2", desk)
    object.__setattr__(config, "MODE", mode)
    return RiskManager(config)


def test_pending_credit_reserves_collateral_once_and_never_counts_credit_as_cash():
    controls = RiskControls(option_commitments=(
        OptionCommitment("credit", D(390), D(10), ("client-order",),
                         options_bp_reserved=D(510), options_bp_reflected=D(380), maintenance_reserved=D(500)),
    ))
    book = manager()._project_book(account(bp="500", orders=(short_order(),)), controls)
    assert (book.cash, book.options_buying_power, book.maintenance, book.option_loss, book.option_count) == (
        D(69990), D(370), D(10500), D(390), 1,
    )
    # A locally prepared/recoverable order has no matched account reflection yet.
    book = manager()._project_book(account(bp="500"), controls)
    assert book.options_buying_power == D(-10)


def test_option_order_costs_for_credit_are_width_minus_credit_plus_friction():
    economics = SimpleNamespace(max_loss=380.0000000002, bp_required=380.0000000002, maint_margin=500)
    cost = option_order_costs(economics, net=D(-120), lots=1, ratios=(1, 1), fee=D(2))
    assert (cost.max_loss, cost.cash_reserved, cost.options_bp_reserved, cost.broker_bp_required,
            cost.maintenance_reserved) == (D(390), D(10), D(510), D(380), D(500))
    large_fee = option_order_costs(economics, net=D(-240), lots=2, ratios=(1, 1), fee=D(25))
    assert large_fee.cash_reserved == D(25)
    assert large_fee.options_bp_reserved == D(1025)


def test_unrecognized_credit_never_funds_other_entries_and_legacy_commitment_is_unchanged():
    working = account(orders=(short_order(),))
    book = manager()._project_book(working, RiskControls())
    assert book.option_book_unmatched and book.cash == working.cash
    controls = RiskControls(option_commitments=(OptionCommitment("legacy", D(390), D(390), ("client-order",)),))
    legacy = manager(desk=False)._project_book(working, controls)
    assert not legacy.option_book_unmatched
    assert legacy.cash == D(69610)


def desk_fixture(*, credit=True):
    registry = pytest.importorskip("stock_agent.options_registry")
    model = pytest.importorskip("stock_agent.options_structs")
    ideas = pytest.importorskip("stock_agent.options_ideas")
    symbol = "SYN"
    if credit:
        family = registry.spec("put_credit_spread").family
        legs = (model.LegSpec("SYN261218P00095000", "sell", "put", 95.0, EXPIRY),
                model.LegSpec("SYN261218P00090000", "buy", "put", 90.0, EXPIRY))
        pr = (stress_leg("put", "95", contracts=-1, contract=legs[0].symbol),
              stress_leg("put", "90", contract=legs[1].symbol, bid=D(".8"), ask=D(".90")))
        proof = ideas.EntryProof(ideas.ProofKind.VOL_RICH, 1, symbol, next(iter(registry.spec(family).views)),
                                 (family,), {"vol": True}, ("synthetic-proof",), asof=NOW,
                                 expires_at=NOW + timedelta(minutes=5))
    else:
        family = registry.spec("long_call").family
        legs = (model.LegSpec("SYN261218C00100000", "buy", "call", 100.0, EXPIRY),)
        pr = (stress_leg(contract=legs[0].symbol),)
        proof = None
    brake = observe_brake(BrakeState(), session=1, pnl=D(0), equity=EQUITY)
    context = DeskRiskContext(TODAY, TODAY + timedelta(days=1), (), D(0), 0, False, brake, D(70000), session_index=1)
    intent = TradeIntent(
        TradeKind.OPTION_OPEN, symbol, qty=D(1), price=D(0), signal_at=NOW,
        raw_conviction=9, effective_conviction=9, structure_id="new-package",
        option_net_premium=D(-120) if credit else D(205), option_family=family, option_stage="active",
        option_cash_debit=D(0) if credit else D(205), option_quote_grade="realtime",
        option_underlying=symbol, option_legs=legs, option_stress_legs=pr, option_earnings_known=True,
        option_entry_proof=proof,
    )
    return intent, RiskControls(options_desk=context)


def test_final_v2_uses_real_registry_payoff_for_signed_credit_and_separate_buying_power():
    intent, controls = desk_fixture()
    risk = manager()
    verdict = risk.evaluate_trade(account(bp="510"), intent, controls=controls)
    assert verdict.ok, verdict.reasons
    assert verdict.after.option_max_loss == D(390)
    assert verdict.after.free_cash == D(69990)
    assert verdict.option_order_risk.options_bp_reserved == D(510)
    assert verdict.option_order_risk.notes == ("dividend date unknown",)
    assert risk.evaluate_trade(account(bp="509.99"), intent, controls=controls).reasons == ("options_buying_power",)
    assert risk.evaluate_trade(account(bp=None), intent, controls=controls).reasons == ("desk_broker_capital_unavailable",)
    assert risk.evaluate_trade(account(), replace(intent, option_cash_debit=D(120)),
                               controls=controls).reasons == ("desk_option_premium_sign",)


def test_final_v2_low_grade_is_paper_one_lot_only_and_drawdown_at_equality_wins():
    intent, controls = desk_fixture(credit=False)
    weak = replace(intent, option_quote_grade="indicative")
    assert manager().evaluate_trade(account(), weak, controls=controls).ok
    two = replace(weak, qty=D(2), option_net_premium=D(410), option_cash_debit=D(410),
                  option_stress_legs=(replace(weak.option_stress_legs[0], contracts=2),))
    assert manager().evaluate_trade(account(), two, controls=controls).reasons == ("desk_probation_lots",)
    assert manager(mode="LIVE").evaluate_trade(account(), weak, controls=controls).reasons == ("desk_realtime_required",)
    drawdown = replace(controls, drawdown=DrawdownState(drawdown=D(".15")))
    assert manager().evaluate_trade(account(), intent, controls=drawdown).reasons == ("drawdown_pause",)


def test_final_v2_uw_flow_stays_at_one_lot_even_with_active_family_and_realtime_quotes():
    intent, controls = desk_fixture()
    pr = tuple(replace(leg, contracts=leg.contracts * 2) for leg in intent.option_stress_legs)
    two = replace(intent, qty=D(2), option_net_premium=D(-240), option_stress_legs=pr, option_idea_source="uw_flow")
    assert "desk_probation_lots" in manager().evaluate_trade(account(), two, controls=controls).reasons
