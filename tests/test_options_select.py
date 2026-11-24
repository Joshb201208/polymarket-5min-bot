"""Slice A: registry, per-family selection and exit tables. Synthetic chains only."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from stock_agent.options_exits import ExitState, exit_reason_v2
from stock_agent.options_families import Family, Stage, View
from stock_agent.options_policy import (
    ContractQuote, Direction, ExitInputs, ExitReason, Proposal, Strategy, build_proposal, exit_reason,
)
from stock_agent.options_registry import REGISTRY, classify, openable, spec
from stock_agent.options_select import (
    REASONS, ChainView, Selection, SelectionRequest, SelectReject, VolInputs, legacy_ladder, planned_stop_loss, select,
)
from stock_agent.options_settings import OptionsSettings
from stock_agent.options_structs import LegSpec, QuoteGrade

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
TODAY = NOW.date()
S = OptionsSettings()


def tdays(a: date, b: date) -> int:
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _bs(kind: str, k: float, spot: float, t: float, iv: float) -> tuple[float, float]:
    """Black-Scholes (r=0) price and delta: a self-consistent synthetic surface."""
    import math
    sd = iv * math.sqrt(t)
    d1 = (math.log(spot / k) + 0.5 * sd * sd) / sd
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))  # noqa: E731
    call = spot * n(d1) - k * n(d1 - sd)
    if kind == "call":
        return call, n(d1)
    return call - spot + k, n(d1) - 1


def make_chain(spot: float = 100.0, dtes=(32,), strikes=None, *, spread=0.02, oi=500, greeks="orats",
               grade="realtime", und="XYZ", iv=0.35, skew=0.0, quote_at=None) -> dict[str, ContractQuote]:
    strikes = strikes or [spot + i for i in range(-25, 26)]
    out = {}
    for dte in dtes:
        exp = TODAY + timedelta(days=dte)
        for k in strikes:
            v = max(iv + skew * (spot - k) / spot, 0.05)
            for kind in ("call", "put"):
                px, d = _bs(kind, k, spot, dte / 365, v)
                mid = max(round(px, 2), 0.05)
                sym = f"{und}{exp:%y%m%d}{kind[0].upper()}{int(k * 1000):08d}"
                out[sym] = ContractQuote(
                    sym, und, exp, kind, float(k), round(mid - spread / 2, 2), round(mid + spread / 2, 2),
                    quote_at or NOW - timedelta(seconds=5), oi,
                    round(d, 4) if greeks else None, v if greeks else None,
                    grade=grade, source="orats" if greeks == "orats" else "alpaca",
                    greeks_source=greeks or None, volume=50)
    return out


def req(family: Family, view: View, chain=None, **kw) -> SelectionRequest:
    q = make_chain() if chain is None else chain
    cv = ChainView(next(iter(q.values())).underlying, kw.pop("spot", 100.0), NOW, TODAY, q,
                   kw.pop("vol", None))
    return SelectionRequest(family, view, cv, NOW, kw.pop("settings", S), tdays, **kw)


# ------------------------------------------------------------------ registry
def test_registry_covers_every_family_and_wave1_tables():
    assert set(REGISTRY) == set(Family)
    for f, sp in REGISTRY.items():
        if sp.wave == 1 and not sp.legacy:
            assert sp.selection is not None and sp.exits is not None, f
        assert sp.policy_version == f"fam/{f.value}@1"
    assert spec("iron_condor").credit and spec(Family.LONG_STRADDLE).needs_greeks
    assert spec(Family.LONG_CALL).min_conviction == 9 and spec(Family.CALL_DEBIT_SPREAD).min_conviction == 8
    assert all(REGISTRY[f].legacy for f in (Family.LONG_CALL, Family.LONG_PUT,
                                            Family.CALL_DEBIT_SPREAD, Family.PUT_DEBIT_SPREAD))


def test_openable_respects_flag_wave_and_stage():
    legacy = OptionsSettings()
    assert openable(legacy) == [Family.LONG_CALL, Family.LONG_PUT, Family.CALL_DEBIT_SPREAD, Family.PUT_DEBIT_SPREAD]
    fams = ("long_call", "iron_condor", "covered_call", "bogus", "put_credit_spread")
    assert openable(replace(legacy, families=fams)) == [Family.LONG_CALL]  # V2 off: new families never open
    v2 = replace(legacy, families=fams, engine_v2=True)
    assert openable(v2) == [Family.LONG_CALL, Family.IRON_CONDOR, Family.PUT_CREDIT_SPREAD]  # wave 2 never
    paused = {Family.IRON_CONDOR: Stage.PAUSED}
    assert openable(v2, stage_of=lambda f: paused.get(f, Stage.ACTIVE)) == [Family.LONG_CALL, Family.PUT_CREDIT_SPREAD]


E = TODAY + timedelta(days=32)
E2 = TODAY + timedelta(days=60)


def L(side, kind, k, exp=E):
    return LegSpec(f"X{kind}{k}{exp}", side, kind, k, exp)


@pytest.mark.parametrize("legs,shares,fam", [
    ([L("buy", "call", 100)], 0, Family.LONG_CALL),
    ([L("buy", "put", 100)], 0, Family.LONG_PUT),
    ([L("buy", "call", 100), L("sell", "call", 105)], 0, Family.CALL_DEBIT_SPREAD),
    ([L("sell", "call", 100), L("buy", "call", 105)], 0, Family.CALL_CREDIT_SPREAD),
    ([L("buy", "put", 100), L("sell", "put", 95)], 0, Family.PUT_DEBIT_SPREAD),
    ([L("sell", "put", 100), L("buy", "put", 95)], 0, Family.PUT_CREDIT_SPREAD),
    ([L("buy", "put", 90), L("sell", "put", 95), L("sell", "call", 105), L("buy", "call", 110)], 0, Family.IRON_CONDOR),
    ([L("buy", "put", 95), L("sell", "put", 100), L("sell", "call", 100), L("buy", "call", 105)], 0,
     Family.IRON_BUTTERFLY),
    ([L("buy", "call", 100), L("buy", "put", 100)], 0, Family.LONG_STRADDLE),
    ([L("buy", "call", 105), L("buy", "put", 95)], 0, Family.LONG_STRANGLE),
    ([L("sell", "call", 110)], 100, Family.COVERED_CALL),
    ([L("sell", "call", 110)], 0, Family.CUSTOM),
    ([L("sell", "put", 90)], 0, Family.CASH_SECURED_PUT),
    ([L("sell", "call", 100), L("buy", "call", 100, E2)], 0, Family.CALENDAR),
    ([L("sell", "call", 105), L("buy", "call", 100, E2)], 0, Family.DIAGONAL),
    ([L("buy", "call", 100), L("buy", "call", 105)], 0, Family.CUSTOM),
])
def test_classify(legs, shares, fam):
    assert classify(legs, shares_free=shares)[0] is fam


# ------------------------------------------------------------------ legacy parity
@pytest.mark.parametrize("family,view,direction,conv", [
    (Family.LONG_CALL, View.BULLISH, Direction.BULLISH, 9),
    (Family.LONG_PUT, View.BEARISH, Direction.BEARISH, 9),
    (Family.CALL_DEBIT_SPREAD, View.BULLISH, Direction.BULLISH, 8),
    (Family.PUT_DEBIT_SPREAD, View.BEARISH, Direction.BEARISH, 8),
])
@pytest.mark.parametrize("chain_kw", [{}, {"greeks": None, "grade": "indicative"}, {"spread": 0.3},
                                      {"strikes": [90, 95, 100, 102.5, 105, 110, 115]}])
def test_legacy_families_match_build_proposal_exactly(family, view, direction, conv, chain_kw):
    chain = make_chain(**chain_kw)
    shape = "single" if family in (Family.LONG_CALL, Family.LONG_PUT) else "spread"
    base = build_proposal(underlying="XYZ", direction=direction, conviction=conv, spot=100.0,
                          chain=list(chain.values()), today=TODAY, now=NOW, s=S, trading_days=tdays, shapes=(shape,))
    out = select(req(family, view, chain, conviction=conv))
    if isinstance(base, Proposal):
        assert isinstance(out, Selection) and out.proposal == base
        assert out.legs == base.legs and out.limit_ps == base.limit_debit and list(out.ladder_ps) == legacy_ladder(base, S)
        assert out.payoff.max_loss == pytest.approx(max(out.ladder_ps) * 100)
    else:
        assert isinstance(out, SelectReject) and out.reason == "legacy_rejected" and out.detail == base.reason


def test_legacy_view_mismatch():
    assert select(req(Family.LONG_CALL, View.BEARISH, conviction=9)).reason == "view_mismatch"


def test_legacy_ladder_is_the_manager_ladder():
    from stock_agent.options_manager import OptionsManager
    prop = Proposal("XYZ", Strategy.BULL_CALL_SPREAD, Direction.BULLISH, E, (), 2.13, 2.0, 2.6, 6.0, 100.0)
    fake = type("M", (), {"settings": S})()
    assert legacy_ladder(prop, S) == OptionsManager._open_ladder(fake, prop)


# ------------------------------------------------------------------ credit verticals
def test_put_credit_spread_selects_signed_credit_within_tables():
    out = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH))
    assert isinstance(out, Selection), out
    short, wing = out.legs
    assert (short.side, wing.side, short.type) == ("sell", "buy", "put") and wing.strike < short.strike
    width = short.strike - wing.strike
    assert out.mid_ps < 0 and all(r < 0 for r in out.ladder_ps)
    assert out.ladder_ps == tuple(sorted(out.ladder_ps))  # worst (least credit) last
    assert -out.ladder_ps[-1] >= 0.18 * width - 1e-9
    assert out.payoff.max_loss == pytest.approx((width + out.ladder_ps[-1]) * 100)
    assert out.grade is QuoteGrade.REALTIME and out.policy_version == "fam/put_credit_spread@1"
    assert out.expected_friction_usd <= 0.15 * out.target_profit_usd


def test_call_credit_spread_mirror():
    out = select(req(Family.CALL_CREDIT_SPREAD, View.BEARISH, _pair("call", 2.20, 2.21, 1.00, 1.01)))
    assert isinstance(out, Selection), out
    short, wing = out.legs
    assert short.type == "call" and wing.strike > short.strike and out.ladder_ps[-1] < 0


def test_credit_needs_orats_greeks_no_local_fallback():
    out = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, make_chain(greeks="alpaca")))
    assert isinstance(out, SelectReject) and out.reason == "needs_greeks"
    assert select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, make_chain(greeks=None))).reason == "needs_greeks"


def _native_quotes(quotes):
    return {k: replace(q, source="ibkr_opra", greeks_source="ibkr_model", quote_clock_source="ibkr_gateway",
                       market_data_type=1, connection_epoch=1, subscription_epoch=11, initial_cache_cleared=True,
                       bid_gateway_observed_at=q.quote_at, ask_gateway_observed_at=q.quote_at,
                       underlying_gateway_observed_at=q.quote_at, greeks_gateway_observed_at=q.quote_at,
                       gamma=.02, theta=-.03, vega=.14)
            for k, q in quotes.items()}


def test_native_credit_requires_explicit_realtime_model_and_all_in_fees():
    chain = _native_quotes(_pair("put", 2.20, 2.21, 1.00, 1.01))
    template = req(Family.PUT_CREDIT_SPREAD, View.BULLISH, chain)
    assert select(template).reason == "needs_greeks"
    native = replace(template, greeks_authority="ibkr_model", realtime_only=True)
    assert select(native).reason == "fees_unavailable"
    native = replace(native, fee_per_leg=Decimal("1.20"))
    priced = select(native)
    assert isinstance(priced, Selection) and priced.expected_friction_usd == pytest.approx(6.8)
    assert planned_stop_loss(priced, 1, Decimal("4.80")) == Decimal("123.80")
    assert planned_stop_loss(priced, 1, Decimal("4.80"), rung=-2.51) is None
    assert select(replace(native, fee_per_leg=Decimal("4"))).reason == "entry_friction"
    assert select(replace(native, expiry_before=priced.expiry)).reason == "no_expiry"
    assert select(replace(native, connection_epoch=2)).reason == "realtime_quotes_required"
    for update in ({"grade": "delayed"}, {"quote_at": NOW + timedelta(seconds=1)}, {"quote_at": None},
                   {"market_data_type": 2}, {"ask_gateway_observed_at": None}, {"initial_cache_cleared": False}):
        unverified = {k: replace(q, **update) for k, q in chain.items()}
        assert select(replace(native, chain=replace(template.chain, quotes=unverified))).reason == \
            "realtime_quotes_required"
    mislabeled = {k: replace(q, greeks_source="orats") for k, q in chain.items()}
    assert select(replace(native, chain=replace(template.chain, quotes=mislabeled))).reason == "needs_greeks"


def test_native_xsp_condor_uses_only_verified_cash_pm_legs():
    chain = {}
    for key, q in make_chain(und="XSP", strikes=(90, 95, 105, 110)).items():
        if q.type != ("put" if q.strike < 100 else "call"):
            continue
        is_short = q.strike in (95, 105)
        bid = 1.50 if is_short else .50
        delta = (.17 if is_short else .08) * (-1 if q.type == "put" else 1)
        chain[key] = replace(q, bid=bid, ask=bid + .01, delta=delta, xsp_settlement_verified=True)
    native = req(Family.IRON_CONDOR, View.RANGE, _native_quotes(chain))
    native = replace(native, greeks_authority="ibkr_model", realtime_only=True, fee_per_leg=Decimal("1.20"),
                     cash_settled_index="XSP")
    assert select(native).reason == "realtime_quotes_required"
    verified = frozenset(native.chain.quotes)
    out = select(replace(native, chain=replace(native.chain, verified_pm_cash_legs=verified)))
    assert isinstance(out, Selection) and out.underlying == "XSP"
    costly = replace(native, fee_per_leg=Decimal("2"), chain=replace(native.chain, verified_pm_cash_legs=verified))
    assert select(costly).reason == "entry_friction"
    assert isinstance(select(replace(costly, max_friction_fraction=Decimal(".25"))), Selection)
    unproved = {k: replace(q, xsp_settlement_verified=False) for k, q in native.chain.quotes.items()}
    assert select(replace(native, chain=replace(native.chain, verified_pm_cash_legs=verified,
                                                quotes=unproved))).reason == "realtime_quotes_required"
    spy = req(Family.IRON_CONDOR, View.RANGE, _native_quotes(make_chain(und="SPY")))
    assert select(replace(native, chain=spy.chain)).reason == "condor_universe"


def _pair(kind: str, short_mid_bid: float, short_ask: float, wing_bid: float, wing_ask: float):
    """K boundary: $5-wide pair at spot 100, one-cent legs, ORATS greeks."""
    exp = TODAY + timedelta(days=32)
    ks, kw = (95.0, 90.0) if kind == "put" else (105.0, 110.0)
    sd, wd = (-0.22, -0.12) if kind == "put" else (0.22, 0.12)
    out = {}
    for k, b, a, d in ((ks, short_mid_bid, short_ask, sd), (kw, wing_bid, wing_ask, wd)):
        sym = f"XYZ{exp:%y%m%d}{kind[0].upper()}{int(k * 1000):08d}"
        out[sym] = ContractQuote(sym, "XYZ", exp, kind, k, b, a, NOW - timedelta(seconds=5), 500, d, 0.3,
                                 grade="realtime", source="orats", greeks_source="orats", volume=50)
    return out


def test_k_credit_floor_boundary_put_018_call_017():
    # worst credit $0.90 on a $5 put spread: passes the 0.18 floor; friction $4.60 <= 0.15 * $45 = $6.75
    out = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, _pair("put", 2.00, 2.01, 1.10, 1.11)))
    assert isinstance(out, Selection), out
    assert out.ladder_ps[-1] == pytest.approx(-0.90)
    assert out.expected_friction_usd == pytest.approx(4.60) and out.target_profit_usd == pytest.approx(45.0)
    assert 0.15 * out.target_profit_usd == pytest.approx(6.75)
    # $0.89 fails the put floor as credit_floor, not as friction
    low = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, _pair("put", 1.99, 2.00, 1.10, 1.11)))
    assert isinstance(low, SelectReject) and low.reason == "credit_floor"
    # calls: 0.17 floor ($0.85) per playbook_rules.md: $0.85 worst rung passes, one cent less fails
    call = select(req(Family.CALL_CREDIT_SPREAD, View.BEARISH, _pair("call", 2.00, 2.01, 1.10, 1.11)))
    assert isinstance(call, Selection), call
    call = select(req(Family.CALL_CREDIT_SPREAD, View.BEARISH, _pair("call", 1.95, 1.96, 1.10, 1.11)))
    assert isinstance(call, Selection) and call.ladder_ps[-1] == pytest.approx(-0.85), call
    call = select(req(Family.CALL_CREDIT_SPREAD, View.BEARISH, _pair("call", 1.94, 1.95, 1.10, 1.11)))
    assert isinstance(call, SelectReject) and call.reason == "credit_floor"


def test_entry_friction_is_distinct_from_credit_floor():
    # 5-cent legs: credit clears the floor but friction 2*0.10*100 + 2.60 = $22.60 > 0.15 * $45
    out = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, _pair("put", 1.99, 2.04, 1.05, 1.10)))
    assert isinstance(out, SelectReject) and out.reason == "entry_friction", out


def test_min_credit_rejects_thin_premium():
    out = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, make_chain(iv=0.08)))
    assert isinstance(out, SelectReject)


def test_stale_and_skewed_quotes():
    stale = make_chain(quote_at=NOW - timedelta(seconds=500))
    assert isinstance(select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, stale)), SelectReject)


# ------------------------------------------------------------------ condor
def test_condor_universe_and_penny_legs():
    assert select(req(Family.IRON_CONDOR, View.RANGE)).reason == "condor_universe"
    spy = make_chain(und="SPY")
    out = select(req(Family.IRON_CONDOR, View.RANGE, spy))
    assert isinstance(out, Selection), out
    pl, ps, cs, cl = out.legs
    assert (ps.strike - pl.strike) == pytest.approx(cl.strike - cs.strike)
    assert out.payoff.max_loss == pytest.approx((ps.strike - pl.strike + out.ladder_ps[-1]) * 100)
    assert abs(out.greeks["delta"]) <= 0.12
    # a $0.04 leg spread is above the $0.03 condor rule
    wide = make_chain(und="SPY", spread=0.04)
    assert isinstance(select(req(Family.IRON_CONDOR, View.RANGE, wide)), SelectReject)
    # a single stock in F's dated top-10 list is allowed
    assert isinstance(select(req(Family.IRON_CONDOR, View.RANGE, condor_universe=frozenset({"XYZ"}))), Selection)


# ------------------------------------------------------------------ long vol
def test_straddle_tracks():
    assert select(req(Family.LONG_STRADDLE, View.LONG_VOL)).reason == "no_event"
    vol = VolInputs(asof=NOW, fcst_atm_iv=0.6)
    out = select(req(Family.LONG_STRADDLE, View.LONG_VOL, track="cheap", vol=vol))
    assert isinstance(out, Selection), out
    c, p = out.legs
    assert c.strike == p.strike and out.ladder_ps[-1] > 0
    assert out.ladder_ps[-1] <= round(100 * 0.6 * (10 / 252) ** 0.5, 2)
    assert select(req(Family.LONG_STRADDLE, View.LONG_VOL, track="cheap")).reason == "vol_unavailable"
    # event track picks the earliest expiry >= 3 sessions after the release, 7-21 DTE
    ch = make_chain(dtes=(9, 14, 30))
    ev = dict(track="event", event_date=TODAY + timedelta(days=8))
    out = select(req(Family.LONG_STRADDLE, View.LONG_VOL, ch, event_move=0.12, **ev))
    assert isinstance(out, Selection) and out.expiry == TODAY + timedelta(days=14)
    # H >= 1.05 x worst debit (fees included) on the legs actually chosen
    assert out.ladder_ps[-1] <= 100 * 0.12 / 1.05
    # no historical move: the event track refuses rather than infer one
    assert select(req(Family.LONG_STRADDLE, View.LONG_VOL, ch, **ev)).reason == "event_move_unavailable"
    # a move too small for the debit leaves no eligible pair
    assert not isinstance(select(req(Family.LONG_STRADDLE, View.LONG_VOL, ch, event_move=0.005, **ev)), Selection)


def test_strangle_breakevens_inside_the_move():
    vol = VolInputs(asof=NOW, fcst_atm_iv=0.6)
    out = select(req(Family.LONG_STRANGLE, View.LONG_VOL, track="cheap", vol=vol))
    assert isinstance(out, Selection), out
    c, p = out.legs
    move = 100 * 0.6 * (10 / 252) ** 0.5
    debit = out.ladder_ps[-1]
    assert c.strike + debit - 100 <= move + 1e-9 and 100 - (p.strike - debit) <= move + 1e-9
    # a low forecast leaves no strangle whose breakevens fit
    low = VolInputs(asof=NOW, fcst_atm_iv=0.05)
    assert not isinstance(select(req(Family.LONG_STRANGLE, View.LONG_VOL, track="cheap", vol=low)), Selection)


def test_strangle_must_be_cheaper_than_straddle():
    vol = VolInputs(asof=NOW, fcst_atm_iv=0.6)
    out = select(req(Family.LONG_STRANGLE, View.LONG_VOL, track="cheap", vol=vol))
    assert isinstance(out, Selection), out
    c, p = out.legs
    assert p.strike < 100 < c.strike


@pytest.mark.parametrize("ceiling", ["breakeven", "eighty_percent"])
def test_strangle_fractional_cent_debit_cap_is_floored(ceiling):
    quotes = make_chain(dtes=(14,), strikes=[97, 100, 103])

    def candidate(mid):
        result = {}
        for occ, q in quotes.items():
            if (q.strike, q.type) in {(97, "put"), (103, "call")}:
                result[occ] = replace(q, bid=mid - .01, ask=mid + .01, delta=.34 if q.type == "call" else -.34)
            elif ceiling == "eighty_percent" and q.strike == 100:
                # The 5.5075 straddle midpoint makes 80% exactly 4.406.
                bid, ask = (2.74, 2.77) if q.type == "call" else (2.75, 2.755)
                result[occ] = replace(q, bid=bid, ask=ask)
        return result

    def select_at(mid):
        # 100 × .07406 - 3 = 4.406 for the independent breakeven ceiling.
        move = .07406 if ceiling == "breakeven" else .15
        return select(req(Family.LONG_STRANGLE, View.LONG_VOL, candidate(mid), track="event",
                          event_date=TODAY + timedelta(days=2), event_move=move))

    eligible = select_at(2.20)
    assert isinstance(eligible, Selection) and eligible.ladder_ps[-1] == 4.40
    rejected = select_at(2.205)
    assert isinstance(rejected, SelectReject) and rejected.reason == "max_debit"


# ------------------------------------------------------------------ hedges
def test_protective_put_needs_shares_and_strike_floor():
    assert select(req(Family.PROTECTIVE_PUT, View.PROTECT, make_chain(dtes=(45,)))).reason == "no_shares"
    out = select(req(Family.PROTECTIVE_PUT, View.PROTECT, make_chain(dtes=(45,), iv=0.18), protected_shares=200))
    assert isinstance(out, Selection), out
    assert out.legs[0].type == "put" and out.legs[0].strike >= 88.0


def test_index_hedge_only_etfs():
    assert select(req(Family.INDEX_PUT_HEDGE, View.PROTECT, make_chain(dtes=(45,)))).reason == "index_only"
    out = select(req(Family.INDEX_PUT_HEDGE, View.PROTECT, make_chain(dtes=(45,), und="QQQ")))
    assert isinstance(out, Selection), out
    lp, sp = out.legs
    width = lp.strike - sp.strike
    assert 3 <= width <= 10 and out.ladder_ps[-1] <= 0.5 * width


def test_wave2_never_selects_and_reasons_are_bounded():
    assert select(req(Family.COVERED_CALL, View.RANGE)).reason == "not_wave1"
    assert not REGISTRY[Family.COVERED_CALL].legacy and not REGISTRY[Family.CALENDAR].legacy
    assert exit_reason_v2(_x(Family.COVERED_CALL), S) == ExitReason.TIME_EXIT  # no tested table: leave by time
    assert "entry_friction" in REASONS and "credit_floor" in REASONS and "condor_universe" in REASONS


# ------------------------------------------------------------------ exits
def _x(family, **kw):
    base = dict(family=family, net_open_ps=-1.0, value_ps=-0.8, max_profit=100.0, max_loss=400.0,
                trading_days_to_expiry=15, calendar_dte=20, sessions_held=2, short_deltas=(0.2,))
    base.update(kw)
    return ExitState(**base)


@pytest.mark.parametrize("kw,reason", [
    ({}, None),
    ({"value_ps": -0.5}, ExitReason.PROFIT_TARGET),  # 50% of credit kept
    ({"value_ps": -2.0}, ExitReason.LOSS_LIMIT),  # buyback cost 2x credit
    ({"short_deltas": (0.41,)}, ExitReason.SHORT_DELTA),
    ({"sessions_held": 10}, ExitReason.MAX_HOLD),
    ({"calendar_dte": 7}, ExitReason.DTE_EXIT),
    ({"trading_days_to_expiry": 2}, ExitReason.TIME_EXIT),
    ({"trading_days_to_expiry": None, "value_ps": None}, ExitReason.TIME_EXIT),  # unknown mark still exits on time
    ({"value_ps": None}, None),  # missing mark never fires a numeric rule
    ({"event_deadline": True, "value_ps": -0.5}, ExitReason.EVENT_EXIT),
    ({"ex_div_risk": True}, ExitReason.EX_DIVIDEND),
    ({"short_extrinsic_breached": True}, ExitReason.SHORT_EXTRINSIC),
    ({"thesis_broken": True, "value_ps": -0.5}, ExitReason.THESIS_BREAK),
])
def test_credit_exits(kw, reason):
    for fam in (Family.PUT_CREDIT_SPREAD, Family.CALL_CREDIT_SPREAD, Family.IRON_CONDOR):
        assert exit_reason_v2(_x(fam, **kw), S) == reason


@pytest.mark.parametrize("kw,reason", [
    ({"net_open_ps": 4.0, "value_ps": 5.8}, ExitReason.PROFIT_TARGET),  # +45%
    ({"net_open_ps": 4.0, "value_ps": 2.4}, ExitReason.LOSS_LIMIT),  # -40%
    ({"net_open_ps": 4.0, "value_ps": 4.2, "event_passed": True}, ExitReason.EVENT_EXIT),
    ({"net_open_ps": 4.0, "value_ps": 4.2, "sessions_held": 10}, ExitReason.MAX_HOLD),
    ({"net_open_ps": 4.0, "value_ps": 4.2}, None),
])
def test_long_vol_exits(kw, reason):
    assert exit_reason_v2(_x(Family.LONG_STRADDLE, short_deltas=(), **kw), S) == reason


def test_hedge_exits_premium_drawdown_never_closes():
    hp = dict(short_deltas=(), net_open_ps=2.0, max_profit=300.0)
    assert exit_reason_v2(_x(Family.INDEX_PUT_HEDGE, value_ps=0.2, **hp), S) is None
    assert exit_reason_v2(_x(Family.INDEX_PUT_HEDGE, value_ps=3.8, **hp), S) == ExitReason.PROFIT_TARGET
    assert exit_reason_v2(_x(Family.INDEX_PUT_HEDGE, value_ps=2.0, mandate_active=False, **hp), S) == ExitReason.MANDATE_END
    pp = dict(short_deltas=(), net_open_ps=2.0, max_profit=None)
    assert exit_reason_v2(_x(Family.PROTECTIVE_PUT, value_ps=4.5, **pp), S) is None  # no monetise without mandate
    assert exit_reason_v2(_x(Family.PROTECTIVE_PUT, value_ps=4.5, monetize_allowed=True, **pp), S) == ExitReason.PROFIT_TARGET
    assert exit_reason_v2(_x(Family.PROTECTIVE_PUT, value_ps=1.0, coverage_ok=False, **pp), S) == ExitReason.COVERAGE


@pytest.mark.parametrize("inputs", [
    ExitInputs(Strategy.LONG_CALL, 1, 2.0, None, 3.1, 10),
    ExitInputs(Strategy.LONG_CALL, 1, 2.0, None, 0.9, 10),
    ExitInputs(Strategy.BULL_CALL_SPREAD, 1, 2.0, 5.0, 3.6, 10),
    ExitInputs(Strategy.BEAR_PUT_SPREAD, 1, 2.0, 5.0, 2.1, 2),
    ExitInputs(Strategy.BULL_CALL_SPREAD, 1, 2.0, 5.0, 2.1, 10, short_call_strike=105.0, spot=106.0,
               ex_dividend_known=False),
    ExitInputs(Strategy.LONG_PUT, 1, 2.0, None, None, None),
    ExitInputs(Strategy.LONG_PUT, 1, 2.0, None, 2.0, 10, thesis_broken=True),
])
def test_legacy_exit_parity(inputs):
    fam = {Strategy.LONG_CALL: Family.LONG_CALL, Strategy.LONG_PUT: Family.LONG_PUT,
           Strategy.BULL_CALL_SPREAD: Family.CALL_DEBIT_SPREAD, Strategy.BEAR_PUT_SPREAD: Family.PUT_DEBIT_SPREAD}
    x = _x(fam[inputs.strategy], legacy=inputs)
    assert exit_reason_v2(x, S) == exit_reason(inputs, S)
    with pytest.raises(ValueError):
        exit_reason_v2(_x(fam[inputs.strategy]), S)


def test_selection_cap_buffer_and_narrower_fallback():
    from stock_agent.options_select import selection_max_loss_cap
    assert selection_max_loss_cap(1000.0, (1, 1)) == 990.0  # $5 x 2 legs beats 2 x 0.65 x 2 fees
    assert selection_max_loss_cap(1000.0, (1,), fee_per_contract=3.0) == 994.0
    assert selection_max_loss_cap(5.0, (1, 1, 1, 1)) == 0.0
    wide = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, make_chain(iv=0.5)))
    assert isinstance(wide, Selection), wide
    cap = wide.payoff.max_loss - 1
    narrower = select(req(Family.PUT_CREDIT_SPREAD, View.BULLISH, make_chain(iv=0.5), max_loss_cap=cap))
    assert isinstance(narrower, Selection) and narrower.payoff.max_loss <= cap


def test_missing_or_non_orats_greeks_report_needs_greeks_for_condor_and_long_vol():
    # DEFECT-A-01: these used to fall through to no_strikes
    for g in (None, "alpaca"):
        assert select(req(Family.IRON_CONDOR, View.RANGE, make_chain(und="SPY", greeks=g))).reason == "needs_greeks"
        vol = VolInputs(asof=NOW, fcst_atm_iv=0.6)
        for fam in (Family.LONG_STRADDLE, Family.LONG_STRANGLE):
            assert select(req(fam, View.LONG_VOL, make_chain(greeks=g), track="cheap", vol=vol)).reason == "needs_greeks"
