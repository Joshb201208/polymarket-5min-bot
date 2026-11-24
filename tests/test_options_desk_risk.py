from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.config import Config
from stock_agent.ledger import BookSnapshot, Holding, OpenOrder, PositionMeta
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
    StressScenario,
    StressStock,
    _package_stress,
    _stock_delivery_margin_per_share,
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
                    session_risk=D(0), session_count=0)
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


def test_r10_held_spanning_spread_charges_certified_loss_even_if_open_risk_decreased():
    held = package("held", "800", earnings_spanning=True, earnings_eligible=True, earnings_loss=D(1000))
    extra = package("candidate", "220", earnings_spanning=True, earnings_eligible=True)
    assert evaluate(extra, (held,)) == ()
    assert evaluate(replace(extra, max_loss=D("220.01")), (held,)) == ("desk_earnings_issuer",)
    others = tuple(replace(held, structure_id=str(i), issuer=str(i), earnings_loss=D(1220)) for i in range(3))
    assert evaluate(replace(extra, issuer="unrelated"), others) == ("desk_earnings_total",)


def test_assignment_limits_use_gross_stock_notional_and_equity():
    p = package(1, assignment=D(30500))
    assert evaluate(p) == ()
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
                   strike=D(strike), contracts=contracts, bid=D(2), ask=D("2.10"), iv=D(".3"),
                   quote_at=NOW, spot_at=NOW, quote_grade="realtime")
    return StressLeg(**(default | override))


def stress(candidate, *, existing=(), stocks=(), equity=EQUITY, maintenance=D(0), friction=D(0), **kwargs):
    return stress_reasons(existing=existing, candidate=candidate, stocks=stocks, equity=equity,
                          maintenance=maintenance, as_of=TODAY, next_session=TODAY + timedelta(days=1),
                          friction=friction, **kwargs)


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
    assert "account_stress_maintenance" in stress((stress_leg(contracts=-1),), maintenance=D("102000"))
    assert "account_stress_maintenance" not in stress((stress_leg(),), maintenance=D("102000"))


def debit_put(symbol, spot, upper, lower):
    return (
        stress_leg("put", upper, contract=f"{symbol}-L", underlying=symbol, issuer=symbol,
                   spot=D(spot), bid=D("10"), ask=D("10.10")),
        stress_leg("put", lower, contract=f"{symbol}-S", underlying=symbol, issuer=symbol,
                   spot=D(spot), bid=D("4"), ask=D("4.10"), contracts=-1),
    )


def test_early_stock_delivery_uses_house_maintenance_and_respects_tighter_asset_floor():
    short_put, short_call = stress_leg("put", contracts=-1), stress_leg(contracts=-1)
    assert _stock_delivery_margin_per_share(short_put, D(100)) == D(30)
    assert _stock_delivery_margin_per_share(short_put, D(5)) == D("2.50")
    assert _stock_delivery_margin_per_share(short_put, D(2)) == D(2)
    assert _stock_delivery_margin_per_share(short_call, D(10)) == D(5)
    assert _stock_delivery_margin_per_share(short_call, D(2)) == D("2.50")
    assert _stock_delivery_margin_per_share(replace(short_put, assignment_maintenance_floor=D(1)), D(100)) == D(100)


def test_matched_debit_assignment_only_offsets_deep_expiry_not_pin_or_early_assignment():
    put = debit_put("SYN", "500", "500", "470")
    stressed = StressScenario("name", "SYN", D("-.10"), D(0), TODAY)
    assert _package_stress(put, stressed, TODAY)[1] == D(13500)
    expiry = replace(stressed, at=EXPIRY)
    assert _package_stress(put, expiry, TODAY)[1] == D(0)
    assert sum((_package_stress((leg,), expiry, TODAY)[1] for leg in put), D(0)) == D(13500)
    pin = replace(expiry, price_move=D("-.0605"))
    assert _package_stress(put, pin, TODAY)[1] > D(0)
    credit = (replace(put[0], contracts=-1), replace(put[1], contracts=1))
    assert _package_stress(credit, expiry, TODAY)[1] == D(13500)


def test_two_etf_debit_spreads_do_not_reserve_full_stock_notional_as_maintenance():
    existing = debit_put("QQQ", "500", "500", "470")
    new = debit_put("SPY", "580", "580", "550")
    assert "account_stress_maintenance" not in stress(
        new, existing=existing, existing_packages=(existing,), equity=D(100000),
    )
    assert "account_stress_maintenance" not in stress(
        new, equity=D(100000), maintenance=D(37500),
        stocks=(StressStock("OTHER", D(1500), D(100)),),
    )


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
                                 (family,), {"policy_preview": True, "conflict_clear": True, "typed_authority": True}, ("synthetic-proof",), asof=NOW,
                                 expires_at=NOW + timedelta(minutes=5))
    else:
        family = registry.spec("long_call").family
        legs = (model.LegSpec("SYN261218C00100000", "buy", "call", 100.0, EXPIRY),)
        pr = (stress_leg(contract=legs[0].symbol),)
        proof = None
    brake = observe_brake(BrakeState(), session=1, pnl=D(0), equity=EQUITY)
    context = DeskRiskContext(TODAY, TODAY + timedelta(days=1), (), D(0), 0, False, brake, session_index=1)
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
    assert risk.evaluate_trade(account(bp=None), intent, controls=controls).ok  # cash fallback
    assert risk.evaluate_trade(account(), replace(intent, option_cash_debit=D(120)),
                               controls=controls).reasons == ("desk_option_premium_sign",)


def test_paper_122k_one_lot_credit_uses_broker_buying_power_waterfall_not_settled_cash():
    intent, controls = desk_fixture()
    intent = replace(intent, option_stage="probation", option_quote_grade="indicative",
                     option_stress_legs=tuple(replace(leg, quote_grade="indicative")
                                              for leg in intent.option_stress_legs))
    snap = replace(account(bp="76000"), equity=D(122000), cash=D(54000), non_marginable_buying_power=D(300))
    risk = manager()
    verdict = risk.evaluate_trade(snap, intent, controls=controls)
    assert verdict.ok, verdict.reasons
    assert verdict.option_order_risk.options_bp_reserved == D(510)
    assert verdict.option_order_risk.assignment_notional == D(9500)
    fallback = replace(snap, options_buying_power=None)
    assert risk.evaluate_trade(fallback, intent, controls=controls).reasons == ("options_buying_power",)
    assert risk.evaluate_trade(replace(fallback, non_marginable_buying_power=D(510)), intent, controls=controls).ok
    assert risk.evaluate_trade(replace(fallback, non_marginable_buying_power=None), intent, controls=controls).ok
    assert risk.evaluate_trade(replace(snap, options_buying_power=D(0)), intent, controls=controls).reasons == (
        "options_buying_power",
    )


def r10_credit_intent():
    intent, controls = desk_fixture()
    proof = intent.option_entry_proof
    return replace(
        intent, option_stage="probation", option_earnings_spanning=True, option_earnings_date=date(2026, 12, 7),
        option_earnings_session_distance=8, option_event_exit_at=datetime(2026, 12, 4, 21, tzinfo=timezone.utc),
        option_entry_proof=replace(proof, predicates={**proof.predicates, "ex_earnings_iv_pair": True}),
    ), controls


def test_r10_session_eight_passes_but_session_seven_and_missing_authority_do_not():
    intent, controls = r10_credit_intent()
    risk = manager()
    snap = account()
    passed = risk.evaluate_trade(snap, intent, controls=controls)
    assert passed.ok, passed.reasons
    for overrides in (
        {"option_earnings_session_distance": 7},
        {"option_event_exit_at": None},
        {"option_event_exit_at": datetime(2026, 12, 7, 21, tzinfo=timezone.utc)},  # print can happen first
        {"option_event_exit_at": datetime(2026, 12, 4, 21)},
        {"option_stage": "active"},  # no above-probation approval for R10
        {"option_entry_proof": desk_fixture()[0].option_entry_proof},
    ):
        check = risk.evaluate_trade(snap, replace(intent, **overrides), controls=controls)
        assert check.reasons == ("desk_earnings_ineligible",), (overrides, check.reasons)
    assert manager(mode="LIVE").evaluate_trade(snap, intent, controls=controls).reasons == (
        "desk_earnings_ineligible",
    )
    check = risk.evaluate_trade(snap, replace(intent, option_earnings_spanning=False,
                                            option_earnings_session_distance=7), controls=controls)
    assert check.reasons == ("desk_earnings_ineligible",)  # caller cannot hide expiry overlap
    assert not risk.evaluate_trade(snap, replace(intent, option_earnings_known=False), controls=controls).ok
    stale = replace(intent.option_entry_proof, expires_at=NOW)
    assert risk.evaluate_trade(snap, replace(intent, option_entry_proof=stale), controls=controls).reasons == (
        "desk_proof",
    )


def test_r10_waiver_extends_to_stock_call_verticals_not_condors():
    registry = pytest.importorskip("stock_agent.options_registry")
    model = pytest.importorskip("stock_agent.options_structs")
    intent, controls = r10_credit_intent()
    call_legs = (
        model.LegSpec("SYN261218C00105000", "sell", "call", 105.0, EXPIRY),
        model.LegSpec("SYN261218C00110000", "buy", "call", 110.0, EXPIRY),
    )
    marks = (
        stress_leg("call", "105", contracts=-1, contract=call_legs[0].symbol),
        stress_leg("call", "110", contract=call_legs[1].symbol, bid=D(".8"), ask=D(".90")),
    )
    call = replace(intent, option_family="call_credit_spread", option_legs=call_legs, option_stress_legs=marks,
                   option_entry_proof=replace(intent.option_entry_proof, families=("call_credit_spread",),
                                              view=next(iter(registry.spec("call_credit_spread").views))))
    verdict = manager().evaluate_trade(account(), call, controls=controls)
    assert verdict.ok, verdict.reasons
    condor = replace(
        intent, option_family="iron_condor", option_legs=intent.option_legs + call_legs,
        option_stress_legs=intent.option_stress_legs + marks,
        option_entry_proof=replace(intent.option_entry_proof, families=("iron_condor",),
                                   view=next(iter(registry.spec("iron_condor").views))),
    )
    assert manager().evaluate_trade(account(), condor, controls=controls).reasons == ("desk_earnings_ineligible",)


def test_final_v2_low_grade_is_paper_one_lot_only_and_drawdown_at_equality_wins():
    intent, controls = desk_fixture(credit=False)
    weak = replace(intent, option_quote_grade="indicative",
                   option_stress_legs=(replace(intent.option_stress_legs[0], quote_grade="indicative"),))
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


def test_normalized_stress_inputs_keep_original_timestamp_and_reject_stale_or_future_spot():
    good = stress_leg(quote_grade="delayed", quote_delay_s=900, quote_at=NOW - timedelta(seconds=920))
    assert good.fresh(NOW)
    assert not good.fresh(NOW + timedelta(seconds=121))
    assert not replace(good, spot_at=NOW + timedelta(seconds=1)).fresh(NOW)
    assert not replace(good, quote_at=NOW - timedelta(seconds=999), quote_delay_s=0).fresh(NOW)
    assert not replace(good, quote_at=None).fresh(NOW)


def test_final_v2_rejects_stale_stress_marks_or_mismatched_quote_grade():
    at, controls = desk_fixture(credit=False)
    stress = at.option_stress_legs[0]
    for stale in (replace(stress, quote_at=NOW - timedelta(seconds=121)),
                  replace(stress, spot_at=NOW - timedelta(seconds=121)), replace(stress, spot_at=None)):
        rejected = manager().evaluate_trade(account(), replace(at, option_stress_legs=(stale,)), controls=controls)
        assert rejected.reasons == ("desk_option_stress_stale",)
    mismatched = replace(at, option_stress_legs=(replace(stress, quote_grade="indicative"),))
    assert manager().evaluate_trade(account(), mismatched, controls=controls).reasons == (
        "desk_option_quote_grade_mismatch",
    )


def test_final_v2_prices_worst_credit_rung_and_checks_margin_against_written_reservation():
    at, controls = desk_fixture()
    risk = manager()
    first = risk.evaluate_trade(account(), replace(at, option_worst_net_premium=D(-90)), controls=controls)
    assert first.ok, first.reasons
    reservation = first.option_order_risk
    assert reservation.max_loss == D(420)
    assert reservation.broker_bp_required == D(410)
    assert reservation.options_bp_reserved == D(510)
    assert reservation.maintenance_reserved == D(500)
    assert risk.evaluate_trade(account(), replace(at, option_worst_net_premium=D(-90),
                                                  option_risk_reservation=reservation), controls=controls).ok
    for bad in (replace(reservation, maintenance_reserved=D("499.99")),
                replace(reservation, options_bp_reserved=D("509.99")),
                replace(reservation, max_loss=D("419.99"))):
        order = replace(at, option_worst_net_premium=D(-90), option_risk_reservation=bad)
        assert risk.evaluate_trade(account(), order, controls=controls).reasons == (
            "desk_option_reservation_insufficient",
        )
    assert risk.evaluate_trade(account(), replace(at, option_worst_net_premium=D(-121)),
                               controls=controls).reasons == ("desk_option_worst_limit",)


def test_final_v2_recomputes_greeks_instead_of_trusting_caller_aggregate():
    model = pytest.importorskip("stock_agent.options_structs")
    at, controls = desk_fixture(credit=False)
    fictional = dict(delta=D(0), gamma=D(0), vega=D(0), theta=D(0))
    contract = "SYN261218C00500000"
    at = replace(at, option_legs=(model.LegSpec(contract, "buy", "call", 500.0, EXPIRY),),
                 option_stress_legs=(stress_leg(strike="500", spot=D(500), contract=contract),),
                 option_greeks=fictional)
    assert "desk_issuer_delta" in manager().evaluate_trade(account(), at, controls=controls).reasons


def stock_fill_books():
    sectors = ("Energy", "Financials", "Industrials", "Information Technology", "Health Care",
               "Real Estate", "Materials", "Utilities", "Communication Services")
    holdings = tuple(Holding(
        f"VX{tag}", D(100), D(100), D(100), D(100), True, D(10000), None,
        meta=PositionMeta(f"lot-{tag}", f"VX{tag}", sector=sector),
    ) for tag, sector in zip("ABCDEFGHI", sectors, strict=True))
    base = replace(account(), equity=D(100_000), long_mv=D(80_000), holdings=holdings[:-1])
    after = replace(base, long_mv=D(90_000), holdings=holdings, cash=D(60_000))
    betas = {holding.symbol: D(2) for holding in holdings}
    betas["SYN"] = D(2)
    brake = observe_brake(BrakeState(), session=1, pnl=D(0), equity=base.equity)
    ctx = DeskRiskContext(TODAY, TODAY + timedelta(days=1), (), D(0), 0, False, brake,
                          stock_betas=betas, session_index=1)
    buy = TradeIntent(TradeKind.BUY, holdings[-1].symbol, D(100), D(100), D(100), sectors[-1],
                      raw_conviction=10, effective_conviction=10, analysis_price=D(100),
                      signal_at=NOW, quote_at=NOW, stop_distance=D(".07"))
    return base, buy, after, RiskControls(options_desk=ctx)


def test_stock_fill_admission_stays_unchanged_and_creates_visible_desk_stress_status():
    risk = manager()
    before, buy, after, controls = stock_fill_books()
    assert "account_stress_index" not in risk.desk_stress_status(before, controls=controls)
    typed = risk.evaluate_trade(before, buy, controls=controls)
    assert typed.ok, typed.reasons
    assert typed == manager(desk=False).evaluate_trade(before, buy, controls=controls)
    assert set(risk.desk_stress_status(after, controls=controls)) == {"account_stress_index", "account_beta_delta"}


def test_stock_fill_then_blocks_new_stress_but_not_a_stress_reducing_option():
    model = pytest.importorskip("stock_agent.options_structs")
    intent, _ = desk_fixture(credit=False)
    risk = manager()
    _, _, after, controls = stock_fill_books()
    call = replace(intent, option_stress_legs=(replace(intent.option_stress_legs[0], beta=D(2)),))
    assert {"account_beta_delta", "account_stress_index"} <= set(
        risk.evaluate_trade(after, call, controls=controls).reasons,
    )
    contract = "SYN261218P00100000"
    put = replace(intent, option_family="long_put", option_legs=(model.LegSpec(contract, "buy", "put", 100.0, EXPIRY),),
                  option_stress_legs=(stress_leg("put", contract=contract, beta=D(2)),))
    result = risk.evaluate_trade(after, put, controls=controls)
    assert result.ok, result.reasons


def pending_buy(symbol="SYN"):
    return OpenOrder("equity-order", "equity-client", symbol, "buy", "limit", D(10), D(0), D(10),
                     D(100), None, "day", "us_equity", NOW, position_intent="buy_to_open")


def test_same_name_working_stock_buy_has_priority_but_unrelated_orders_do_not():
    intent, controls = desk_fixture(credit=False)
    risk = manager()
    denied = risk.evaluate_trade(account(orders=(pending_buy(),)), intent, controls=controls)
    assert denied.reasons == ("desk_pending_stock_buy_priority",)
    assert risk.evaluate_trade(account(orders=(pending_buy("OTHER"),)), intent, controls=controls).ok


def test_protective_put_requires_actual_matching_held_lot_and_reduces_pending_buy_stress():
    structures = pytest.importorskip("stock_agent.options_structs")
    registry = pytest.importorskip("stock_agent.options_registry")
    ideas = pytest.importorskip("stock_agent.options_ideas")
    at, controls = desk_fixture(credit=False)
    family = registry.spec("protective_put")
    proof = ideas.EntryProof(ideas.ProofKind.PROTECT_LOT, 1, "SYN", next(iter(family.views)),
                             (family.family,), {"policy_preview": True, "conflict_clear": True, "typed_authority": True}, ("synthetic-mandate",), asof=NOW,
                             expires_at=NOW + timedelta(minutes=5), position_id="held-lot")
    contract = "SYN261218P00100000"
    at = replace(at, option_family=family.family, option_entry_proof=proof,
                 option_legs=(structures.LegSpec(contract, "buy", "put", 100.0, EXPIRY),),
                 option_stress_legs=(stress_leg("put", contract=contract),))
    snap = account(orders=(pending_buy(),))
    held = Holding("SYN", D(100), D(0), D(100), D(100), True, D(10000), None,
                   meta=PositionMeta("held-lot", "SYN"))
    risk = manager()
    assert risk.evaluate_trade(snap, at, controls=controls).reasons == ("desk_protective_put_uncovered",)
    for bad in (replace(held, qty=D(99)), replace(held, meta=PositionMeta("wrong-lot", "SYN"))):
        assert risk.evaluate_trade(replace(snap, holdings=(bad,)), at,
                                   controls=controls).reasons == ("desk_protective_put_uncovered",)
    covered = replace(snap, holdings=(held,), long_mv=D(10000))
    allowed = risk.evaluate_trade(covered, at, controls=controls)
    assert allowed.ok, allowed.reasons  # qty_available=0 does not cancel/override the existing stop.
    contract = "SYN261218P00070000"
    insufficient = replace(at, option_legs=(structures.LegSpec(contract, "buy", "put", 70.0, EXPIRY),),
                           option_stress_legs=(stress_leg("put", "70", contract=contract),))
    assert "desk_pending_stock_buy_priority" in risk.evaluate_trade(covered, insufficient, controls=controls).reasons


def test_high_notional_credit_keeps_gross_assignment_limit_despite_lower_house_maintenance():
    structures = pytest.importorskip("stock_agent.options_structs")
    at, controls = desk_fixture()
    short, long = "SYN261218P00395000", "SYN261218P00390000"
    at = replace(at, option_legs=(structures.LegSpec(short, "sell", "put", 395.0, EXPIRY),
                                  structures.LegSpec(long, "buy", "put", 390.0, EXPIRY)),
                 option_stress_legs=(stress_leg("put", "395", spot=D(400), contracts=-1, contract=short),
                                     stress_leg("put", "390", spot=D(400), contract=long)))
    verdict = manager().evaluate_trade(account(), at, controls=controls)
    assert verdict.option_order_risk.assignment_notional == D(39500)
    assert "desk_assignment_issuer" in verdict.reasons
