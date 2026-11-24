"""Independent R1-R9 plan-coverage, friction-gate, and public-repo compliance tests (Slice L).

Covers two layers:
1. Baseline & repository invariants that execute on every commit from ``691e98a`` onward:
   - R1/R5 exact 4-family ``691e98a`` proposal & exit parity golden checks.
   - R1/Lead adopted selection friction (``expected_friction_usd <= 0.15 * target_profit_usd``)
     and ``iron_condor`` penny-wide / top-10 volume universe reference math.
   - R3 preservation of account-level ``25%`` margin cushion, ``15%`` auto-trim, and
     ``15%`` rolling drawdown throttle stopping new option opens.
   - R7 public-repository synthetic fixture hygiene & zero leaked vendor tokens/keys.
   - R8 preservation of core ``StateStore.SCHEMA_VERSION == 1`` and ``options_book`` schema ``1``.
2. Live integrated v2 contract assertions (auto-activated as Slices A-K land on ``feat/options-desk``):
   - R1 Wave 1 registry enablement vs Wave 2/3 hard disablement, ETF-only ``index_put_hedge``,
     and bounded-payoff rejection of uncovered shorts / later-expiring short legs.
   - R1 adopted ``friction_too_high`` and ``condor_universe`` gates inside ``options_select.select()``.
   - R2 ``QuoteGrade`` ordering and ``needs_greeks`` hard rejection for credit spreads & condors.
   - R5 universal ``T-2`` ``TIME_EXIT`` across all 11 Wave 1 families.
   - R9 default-off feature flags (``OPTIONS_ENGINE_V2``, ``OPTIONS_DESK_ENABLED``,
     ``OPTIONS_DESK_LEDGER``, ``OPTIONS_EXEC_V2``).
"""

from __future__ import annotations

import importlib
import importlib.util
import pathlib
import re
from datetime import date, datetime, timedelta, timezone

import pytest

from stock_agent.config import Config
from stock_agent.options_book import SCHEMA_VERSION as BOOK_SCHEMA_VERSION
from stock_agent.options_policy import (
    ContractQuote as LegacyContractQuote,
    Direction,
    ExitInputs,
    ExitReason,
    Proposal,
    Strategy,
    build_proposal,
    exit_reason,
    occ_symbol,
    size_structure,
)
from stock_agent.options_settings import OptionsMode, OptionsSettings, load_options_settings
from stock_agent.state_store import SCHEMA_VERSION as CORE_SCHEMA_VERSION

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SYNTHETIC_EQUITY_USD = 100_000.0
NOW_UTC = datetime(2026, 11, 23, 15, 30, tzinfo=timezone.utc)
TODAY = date(2026, 11, 23)
EXPIRY_35D = date(2026, 12, 28)

WAVE_1_FAMILIES = frozenset({
    "long_call",
    "long_put",
    "call_debit_spread",
    "put_debit_spread",
    "put_credit_spread",
    "call_credit_spread",
    "iron_condor",
    "long_straddle",
    "long_strangle",
    "protective_put",
    "index_put_hedge",
})
WAVE_2_FAMILIES = frozenset({
    "iron_butterfly",
    "cash_secured_put",
    "covered_call",
    "collar",
})
WAVE_3_FAMILIES = frozenset({
    "calendar",
    "diagonal",
})
CREDIT_AND_CONDOR_FAMILIES = frozenset({
    "put_credit_spread",
    "call_credit_spread",
    "iron_condor",
})
LEGACY_FOUR_FAMILIES = frozenset({
    "long_call",
    "long_put",
    "call_debit_spread",
    "put_debit_spread",
})

# R3 / Slice K promoted per-trade max-loss basis-point ceilings (hard code cap = 300 bps).
EXPECTED_PROMOTED_MAX_LOSS_BPS = {
    "long_call": 125,
    "long_put": 125,
    "call_debit_spread": 175,
    "put_debit_spread": 175,
    "put_credit_spread": 150,
    "call_credit_spread": 150,
    "iron_condor": 125,
    "long_straddle": 125,
    "long_strangle": 100,
    "protective_put": 100,
    "index_put_hedge": 150,
}


def _weekdays_between(start: date, end: date) -> int:
    count = 0
    cursor = start
    while cursor < end:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            count += 1
    return count


def _require_module(module_name: str):
    if importlib.util.find_spec(module_name) is None:
        pytest.skip(f"{module_name} not yet integrated on current branch")
    return importlib.import_module(module_name)


def _reference_expected_friction_usd(
    leg_spreads_and_ratios: tuple[tuple[float, int], ...],
    *,
    fee_per_leg_side_usd: float = 0.65,
) -> float:
    """Reference formula for REQ-R1-04 (INTERFACES.md v1.3 item 6 & playbook_rules.md)."""
    spread_rt_usd = sum((spread_ps * ratio) * 100.0 for spread_ps, ratio in leg_spreads_and_ratios)
    fees_rt_usd = sum(2.0 * fee_per_leg_side_usd * ratio for _, ratio in leg_spreads_and_ratios)
    return round(spread_rt_usd + fees_rt_usd, 4)


# ---------------------------------------------------------------------------
# 1. Always-on R1 / R3 / R5 / R7 / R8 baseline & public-repo compliance checks
# ---------------------------------------------------------------------------


def test_r3_account_level_guardrails_preserved() -> None:
    """R3 requires 25% margin cushion floor, 15% auto-trim, and 15% drawdown brake untouched."""
    cfg = Config(_env_file=None)
    assert cfg.MARGIN_MIN_EXCESS_PCT == pytest.approx(0.25)
    assert cfg.MARGIN_TRIM_EXCESS_PCT == pytest.approx(0.15)
    assert cfg.DRAWDOWN_THROTTLE_PCT == pytest.approx(0.15)
    assert cfg.MARGIN_TRIM_EXCESS_PCT < cfg.MARGIN_MIN_EXCESS_PCT

    # Drawdown brake must continue to block new option sizing on baseline policy.
    halted = size_structure(
        250.0,
        equity=SYNTHETIC_EQUITY_USD,
        open_count=0,
        open_max_loss=0.0,
        drawdown_halt=True,
        s=OptionsSettings(),
    )
    assert halted.qty == 0
    assert "drawdown" in halted.reason.lower()


def test_r8_core_and_book_schema_versions_remain_v1() -> None:
    """R8 requires core StateStore SCHEMA_VERSION == 1 and kv book schema == 1 for 691e98a rollback."""
    assert CORE_SCHEMA_VERSION == 1
    assert BOOK_SCHEMA_VERSION == 1


@pytest.mark.parametrize(
    ("direction", "conviction", "expected_strategy"),
    [
        (Direction.BULLISH, 8, Strategy.BULL_CALL_SPREAD),
        (Direction.BEARISH, 8, Strategy.BEAR_PUT_SPREAD),
    ],
)
def test_r1_legacy_spread_parity_baseline_pinned(
    direction: Direction,
    conviction: int,
    expected_strategy: Strategy,
) -> None:
    """R1 requires existing four debit strategies to keep 691e98a selection and T-2 exit behavior."""
    kind = "call" if direction is Direction.BULLISH else "put"
    quotes = []
    for strike in (90, 95, 100, 105, 110, 115):
        intrinsic = max(100.0 - strike, 0.0) if kind == "call" else max(strike - 100.0, 0.0)
        mid = intrinsic + 3.0 * max(0.2, 1.0 - abs(100.0 - strike) / 25.0)
        quotes.append(
            LegacyContractQuote(
                symbol=occ_symbol("AAA", EXPIRY_35D, kind, float(strike)),
                underlying="AAA",
                expiry=EXPIRY_35D,
                type=kind,
                strike=float(strike),
                bid=round(mid - 0.05, 2),
                ask=round(mid + 0.05, 2),
                quote_at=NOW_UTC,
                open_interest=500,
            )
        )
    proposal = build_proposal(
        underlying="AAA",
        direction=direction,
        conviction=conviction,
        spot=100.0,
        chain=quotes,
        today=TODAY,
        now=NOW_UTC,
        s=OptionsSettings(),
        trading_days=_weekdays_between,
    )
    assert isinstance(proposal, Proposal)
    assert proposal.strategy is expected_strategy
    assert proposal.expiry == EXPIRY_35D

    # R5 T-2 mandatory exit must fire even if option mark is None.
    due = ExitInputs(
        strategy=expected_strategy,
        qty=1,
        entry_debit=proposal.limit_debit,
        width=proposal.width,
        value_now=None,
        trading_days_left=2,
    )
    assert exit_reason(due, OptionsSettings()) is ExitReason.TIME_EXIT


def test_req_r1_04_adopted_friction_and_condor_math_reference() -> None:
    """REQ-R1-04: wide mid-cap 4-leg condor exceeds 15% target profit; penny-wide ETF condor passes."""
    # 1. Penny-wide SPY condor: $0.01 spread on each of 4 legs, $1.60 opening credit -> $80 target profit (50%).
    spy_friction = _reference_expected_friction_usd(((0.01, 1), (0.01, 1), (0.01, 1), (0.01, 1)))
    spy_target = 0.50 * 160.0  # $80.00
    assert spy_friction == pytest.approx(4.00 + 5.20)  # $9.20 total round-trip friction
    assert spy_friction <= 0.15 * spy_target  # 11.5% <= 15.0%

    # 2. Mid-cap 4-leg condor: $0.08 spread on each leg, $1.40 opening credit -> $70 target profit (50%).
    midcap_friction = _reference_expected_friction_usd(((0.08, 1), (0.08, 1), (0.08, 1), (0.08, 1)))
    midcap_target = 0.50 * 140.0  # $70.00
    assert midcap_friction == pytest.approx(32.00 + 5.20)  # $37.20 total round-trip friction
    assert midcap_friction > 0.15 * midcap_target  # 53.1% >> 15.0% -> must reject


def test_r7_public_repo_tests_free_of_live_tokens_and_vendor_dumps() -> None:
    """R7: public repo must contain zero live query tokens, secret keys, or raw ORATS/UW dumps."""
    tests_dir = REPO_ROOT / "tests"
    secret_patterns = (
        re.compile(r"api\.orats\.io/datav2/[^\s\"']*token=[A-Za-z0-9_-]{16,}"),
        re.compile(r"Authorization:\s*Bearer\s+[A-Za-z0-9._-]{24,}"),
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    )
    # A genuine raw ORATS strikes/cores vendor dump carries clusters of camelCase vendor metadata keys.
    raw_orats_dump_keys = (
        '"quoteDate"',
        '"updatedAt"',
        '"snapShotEstTime"',
        '" snapShotDate"',
        '"cOpra"',
        '"pOpra"',
    )

    scanned = 0
    for path in sorted(tests_dir.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".json", ".txt", ".csv", ".yaml", ".yml"}:
            continue
        if path.name == "test_options_plan_coverage_l.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        scanned += 1
        for pat in secret_patterns:
            assert pat.search(text) is None, f"R7 violation: credential pattern leaked in {path.relative_to(REPO_ROOT)}"
        matched_vendor_keys = sum(1 for k in raw_orats_dump_keys if k in text)
        assert matched_vendor_keys < 4, (
            f"R7 violation: raw vendor payload signature found in {path.relative_to(REPO_ROOT)}"
        )
    assert scanned >= 10


# ---------------------------------------------------------------------------
# 2. Integrated v2 R1-R9 contract tests (auto-run when v2 modules are present)
# ---------------------------------------------------------------------------


def test_r9_all_v2_feature_flags_default_off() -> None:
    """R9: every new v2 options desk flag must default off when environment is empty."""
    settings = load_options_settings(None, {})
    assert settings.mode is OptionsMode.DEFINED_RISK
    for attr in ("engine_v2", "desk_enabled", "desk_ledger", "exec_v2"):
        if hasattr(settings, attr):
            assert getattr(settings, attr) is False, f"Flag {attr} must default False"

    cfg = Config(_env_file=None)
    for flag in ("OPTIONS_ENGINE_V2", "OPTIONS_DESK_ENABLED", "OPTIONS_DESK_LEDGER", "OPTIONS_EXEC_V2"):
        if hasattr(cfg, flag):
            assert bool(getattr(cfg, flag)) is False, f"Config.{flag} must default False"


def test_r1_r2_r3_r4_registry_waves_ceilings_and_authority() -> None:
    """R1/R2/R3/R4: verify 17-family registry waves, Wave 2/3 block, bps ceilings, and authorities."""
    fam_mod = _require_module("stock_agent.options_families")
    reg_mod = _require_module("stock_agent.options_registry")

    family_values = {f.value for f in fam_mod.Family}
    assert WAVE_1_FAMILIES.issubset(family_values)
    assert WAVE_2_FAMILIES.issubset(family_values)
    assert WAVE_3_FAMILIES.issubset(family_values)

    for fname in WAVE_1_FAMILIES:
        sp = reg_mod.spec(fname)
        assert sp.wave == 1
        assert 0 < sp.per_trade_max_loss_bps <= 300, f"R3 300 bps ceiling violated on {fname}"
        assert sp.per_trade_max_loss_bps == EXPECTED_PROMOTED_MAX_LOSS_BPS[fname]
        if fname in LEGACY_FOUR_FAMILIES:
            assert sp.authority == "equity_thesis"
            assert sp.min_conviction in {8, 9}
        else:
            assert sp.authority == "desk_proof"
        if fname in CREDIT_AND_CONDOR_FAMILIES:
            assert sp.needs_greeks is True, f"R2 requires needs_greeks=True for {fname}"

    for fname in WAVE_2_FAMILIES | WAVE_3_FAMILIES:
        sp = reg_mod.spec(fname)
        assert sp.wave in {2, 3}, f"Wave 2/3 family {fname} must not have wave == 1"

    # Even if Wave 2/3 names are passed in OPTIONS_FAMILIES, openable() must never include them.
    all_names = ",".join(sorted(WAVE_1_FAMILIES | WAVE_2_FAMILIES | WAVE_3_FAMILIES))
    s_v2 = load_options_settings(
        None,
        {
            "OPTIONS_ENGINE_V2": "true",
            "OPTIONS_DESK_ENABLED": "true",
            "OPTIONS_FAMILIES": all_names,
        },
    )
    opened = {f.value for f in reg_mod.openable(s_v2, stage_of=lambda _f: fam_mod.Stage.PROBATION)}
    assert opened.isdisjoint(WAVE_2_FAMILIES | WAVE_3_FAMILIES)


def test_r1_r3_payoff_engine_rejects_naked_shorts_and_prices_condor_exactly() -> None:
    """R1/R3: payoff() must reject uncovered shorts/straddles and compute exact credit/condor risk."""
    structs_mod = _require_module("stock_agent.options_structs")
    payoff_mod = _require_module("stock_agent.options_payoff")

    LegSpec = structs_mod.LegSpec

    # 1. Naked short call -> unbounded upside -> bounded=False
    naked_call = (LegSpec("AAA261228C00105000", "sell", "call", 105.0, EXPIRY_35D, 1),)
    res_nc = payoff_mod.payoff(naked_call, -2.10, shares=0)
    assert res_nc.bounded is False

    # 2. Short straddle -> unbounded upside -> bounded=False
    short_straddle = (
        LegSpec("AAA261228P00100000", "sell", "put", 100.0, EXPIRY_35D, 1),
        LegSpec("AAA261228C00100000", "sell", "call", 100.0, EXPIRY_35D, 1),
    )
    res_ss = payoff_mod.payoff(short_straddle, -5.00, shares=0)
    assert res_ss.bounded is False

    # 3. Short leg expiring AFTER long leg -> uncovered after near expiry -> bounded=False
    later_exp = EXPIRY_35D + timedelta(days=28)
    bad_diagonal = (
        LegSpec("AAA261228C00100000", "buy", "call", 100.0, EXPIRY_35D, 1),
        LegSpec("AAA270125C00105000", "sell", "call", 105.0, later_exp, 1),
    )
    res_diag = payoff_mod.payoff(bad_diagonal, 0.50, shares=0)
    assert res_diag.bounded is False

    # 4. Balanced 5-wide SPY Iron Condor at -$1.60 credit -> max_profit = $160, max_loss = $340, bp = $500
    condor_legs = (
        LegSpec("SPY261228P00475000", "buy", "put", 475.0, EXPIRY_35D, 1),
        LegSpec("SPY261228P00480000", "sell", "put", 480.0, EXPIRY_35D, 1),
        LegSpec("SPY261228C00520000", "sell", "call", 520.0, EXPIRY_35D, 1),
        LegSpec("SPY261228C00525000", "buy", "call", 525.0, EXPIRY_35D, 1),
    )
    res_ic = payoff_mod.payoff(condor_legs, -1.60, shares=0)
    assert res_ic.bounded is True
    assert res_ic.max_profit == pytest.approx(160.0)
    assert res_ic.max_loss == pytest.approx(340.0)
    assert res_ic.bp_required == pytest.approx(340.0)
    assert res_ic.maint_margin == pytest.approx(500.0)
    assert res_ic.assignment_notional == pytest.approx((480.0 + 520.0) * 100.0)


def test_r2_quote_grade_weakest_ordering() -> None:
    """R2: QuoteGrade weakest() must rank unavailable < indicative < delayed < realtime."""
    structs_mod = _require_module("stock_agent.options_structs")
    QuoteGrade = structs_mod.QuoteGrade
    weakest_fn = getattr(structs_mod, "weakest", None) or getattr(QuoteGrade, "weakest")

    assert weakest_fn([QuoteGrade.REALTIME, QuoteGrade.REALTIME]) is QuoteGrade.REALTIME
    assert weakest_fn([QuoteGrade.REALTIME, QuoteGrade.DELAYED]) is QuoteGrade.DELAYED
    assert weakest_fn([QuoteGrade.DELAYED, QuoteGrade.INDICATIVE]) is QuoteGrade.INDICATIVE
    if hasattr(QuoteGrade, "UNAVAILABLE"):
        assert weakest_fn([QuoteGrade.INDICATIVE, QuoteGrade.UNAVAILABLE]) is QuoteGrade.UNAVAILABLE


def test_r1_r2_select_enforces_etf_hedge_needs_greeks_condor_universe_and_friction() -> None:
    """R1/R2 + Slice L mandate: verify ETF-only hedge, needs_greeks, condor_universe, and <=15% friction."""
    fam_mod = _require_module("stock_agent.options_families")
    structs_mod = _require_module("stock_agent.options_structs")
    sel_mod = _require_module("stock_agent.options_select")

    Family = fam_mod.Family
    View = fam_mod.View
    QuoteGrade = structs_mod.QuoteGrade
    ContractQuote = sel_mod.ContractQuote
    ChainView = sel_mod.ChainView
    VolInputs = sel_mod.VolInputs
    SelectionRequest = sel_mod.SelectionRequest
    SelectReject = sel_mod.SelectReject
    Selection = sel_mod.Selection

    s_v2 = load_options_settings(
        None,
        {
            "OPTIONS_ENGINE_V2": "true",
            "OPTIONS_DESK_ENABLED": "true",
            "OPTIONS_FAMILIES": ",".join(sorted(WAVE_1_FAMILIES)),
        },
    )

    def _build_chain(
        underlying: str,
        spot: float,
        spread_ps: float,
        *,
        with_greeks: bool = True,
        greeks_source: str = "orats",
        vol: object | None = "default",
    ):
        # Synthetic liquid $500-scale chain (or scaled proportionally to spot) with
        # realistic option mids & deltas so credit verticals and condors clear 0.28x width
        # credit floors on tight spreads and isolate the <=15% friction gate on wide spreads.
        scale = spot / 500.0
        put_curve = (
            (-20.0, -0.10, 1.60),
            (-10.0, -0.22, 5.00),
            (-5.0, -0.34, 7.20),
            (0.0, -0.49, 10.00),
            (5.0, -0.62, 13.40),
            (10.0, -0.74, 17.30),
        )
        call_curve = (
            (-10.0, 0.74, 17.30),
            (-5.0, 0.62, 13.40),
            (0.0, 0.51, 10.00),
            (5.0, 0.34, 7.20),
            (10.0, 0.22, 5.00),
            (20.0, 0.10, 1.60),
        )
        quotes = {}
        for right, curve in (("put", put_curve), ("call", call_curve)):
            for offset, delta, base_mid in curve:
                k = round(spot + offset * scale, 2)
                mid = round(base_mid * scale, 2)
                bid = round(max(0.05, mid - spread_ps / 2.0), 2)
                ask = round(bid + spread_ps, 2)
                sym = occ_symbol(underlying, EXPIRY_35D, right, k)
                q_kwargs = {
                    "symbol": sym,
                    "underlying": underlying,
                    "expiry": EXPIRY_35D,
                    "type": right,
                    "strike": k,
                    "bid": bid,
                    "ask": ask,
                    "quote_at": NOW_UTC,
                    "open_interest": 2500,
                    "grade": QuoteGrade.REALTIME,
                    "delta": delta if with_greeks else None,
                    "iv": 0.28 if with_greeks else None,
                    "greeks_source": greeks_source if with_greeks else "none",
                }
                quotes[sym] = ContractQuote(**q_kwargs)
        if vol == "default":
            vol_obj = VolInputs(
                asof=NOW_UTC,
                iv_pct_1y=0.72,
                iv30=0.28,
                hv20=0.20,
                fcst_atm_iv=0.21,
                implied_earn_move=None,
                next_earn=None,
                next_earn_tod=None,
            )
        else:
            vol_obj = vol
        return ChainView(
            underlying=underlying,
            spot=spot,
            spot_at=NOW_UTC,
            today=TODAY,
            quotes=quotes,
            vol=vol_obj,
        )

    # 1. R1: SPX rejected on index_put_hedge (ETF options SPY/QQQ/IWM only).
    spx_chain = _build_chain("SPX", 500.0, 0.02)
    spx_res = sel_mod.select(
        SelectionRequest(
            family=Family.INDEX_PUT_HEDGE,
            view=View.PROTECT,
            chain=spx_chain,
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(spx_res, SelectReject)
    assert spx_res.reason == "index_only"

    # 2. R2: needs_greeks families reject with needs_greeks when ORATS Greeks are missing or non-ORATS.
    for credit_fam, fam_view in (
        (Family.PUT_CREDIT_SPREAD, View.BULLISH),
        (Family.CALL_CREDIT_SPREAD, View.BEARISH),
        (Family.IRON_CONDOR, View.RANGE),
    ):
        no_greek_chain = _build_chain("SPY", 500.0, 0.01, with_greeks=False, vol=None)
        rej = sel_mod.select(
            SelectionRequest(
                family=credit_fam,
                view=fam_view,
                chain=no_greek_chain,
                now=NOW_UTC,
                settings=s_v2,
                trading_days=_weekdays_between,
            )
        )
        assert isinstance(rej, SelectReject)
        assert rej.reason == "needs_greeks"

    alpaca_only_chain = _build_chain("SPY", 500.0, 0.01, with_greeks=True, greeks_source="alpaca")
    straddle_rej = sel_mod.select(
        SelectionRequest(
            family=Family.LONG_STRADDLE,
            view=View.LONG_VOL,
            track="cheap",
            chain=alpaca_only_chain,
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(straddle_rej, SelectReject)
    assert straddle_rej.reason == "needs_greeks"

    # 3. REQ-R1-04: iron_condor on non-ETF ticker without top-10 volume proof rejects with condor_universe.
    midcap_chain = _build_chain("MIDC", 100.0, 0.01)
    condor_midcap = sel_mod.select(
        SelectionRequest(
            family=Family.IRON_CONDOR,
            view=View.RANGE,
            chain=midcap_chain,
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(condor_midcap, SelectReject)
    assert condor_midcap.reason == "condor_universe"

    # 4. REQ-R1-04: SPY iron_condor with wide $0.06 leg spreads rejects ($0.03 max leg spread).
    wide_spy_chain = _build_chain("SPY", 500.0, 0.06)
    wide_condor = sel_mod.select(
        SelectionRequest(
            family=Family.IRON_CONDOR,
            view=View.RANGE,
            chain=wide_spy_chain,
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(wide_condor, SelectReject)
    assert wide_condor.reason == "wide_leg"

    # 5. REQ-R1-04: isolated <=15% friction gate on put_credit_spread:
    # Tight $0.02 leg spread -> selected with expected_friction_usd <= 0.15 * target_profit_usd;
    # Wide $0.14 leg spread (same mids, <=12% per-leg spread, passes credit_floor) -> entry_friction reject.
    tight_credit = sel_mod.select(
        SelectionRequest(
            family=Family.PUT_CREDIT_SPREAD,
            view=View.BULLISH,
            chain=_build_chain("SPY", 500.0, 0.02),
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(tight_credit, Selection)
    assert tight_credit.target_profit_usd is not None and tight_credit.target_profit_usd > 0
    assert tight_credit.expected_friction_usd <= 0.15 * tight_credit.target_profit_usd + 1e-9

    wide_credit = sel_mod.select(
        SelectionRequest(
            family=Family.PUT_CREDIT_SPREAD,
            view=View.BULLISH,
            chain=_build_chain("SPY", 500.0, 0.14),
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(wide_credit, SelectReject)
    assert wide_credit.reason in {"entry_friction", "friction_too_high"}

    # 6. REQ-R1-04: penny-wide ($0.01) SPY iron_condor is selected and satisfies <= 15% friction.
    tight_condor = sel_mod.select(
        SelectionRequest(
            family=Family.IRON_CONDOR,
            view=View.RANGE,
            chain=_build_chain("SPY", 500.0, 0.01),
            now=NOW_UTC,
            settings=s_v2,
            trading_days=_weekdays_between,
        )
    )
    assert isinstance(tight_condor, Selection)
    assert tight_condor.target_profit_usd is not None and tight_condor.target_profit_usd > 0
    assert tight_condor.expected_friction_usd <= 0.15 * tight_condor.target_profit_usd + 1e-9


def test_r5_universal_t_minus_2_exit_across_all_wave1_families() -> None:
    """R5: every Wave 1 family must exit flat at T-2 trading days before expiry, even without a mark."""
    fam_mod = _require_module("stock_agent.options_families")
    exits_mod = _require_module("stock_agent.options_exits")

    ExitState = exits_mod.ExitState
    s_default = OptionsSettings()
    legacy_strategy_map = {
        "long_call": Strategy.LONG_CALL,
        "long_put": Strategy.LONG_PUT,
        "call_debit_spread": Strategy.BULL_CALL_SPREAD,
        "put_debit_spread": Strategy.BEAR_PUT_SPREAD,
    }
    for fname in sorted(WAVE_1_FAMILIES):
        family = fam_mod.Family(fname)
        is_credit = fname in CREDIT_AND_CONDOR_FAMILIES
        legacy_inp = None
        if fname in legacy_strategy_map:
            legacy_inp = ExitInputs(
                strategy=legacy_strategy_map[fname],
                qty=1,
                entry_debit=2.00,
                width=5.0 if "spread" in fname else None,
                value_now=None,
                trading_days_left=2,
            )
        state = ExitState(
            family=family,
            net_open_ps=-1.50 if is_credit else 2.00,
            value_ps=None,
            max_profit=150.0 if is_credit else 300.0,
            max_loss=350.0 if is_credit else 200.0,
            trading_days_to_expiry=2,
            calendar_dte=4,
            sessions_held=8,
            short_deltas=(-0.20,) if is_credit else (),
            event_passed=None,
            thesis_broken=False,
            ex_div_risk=False,
            legacy=legacy_inp,
        )
        reason = exits_mod.exit_reason_v2(state, s_default)
        assert reason is ExitReason.TIME_EXIT, f"R5 violation: {fname} failed to fire TIME_EXIT at T-2"


def test_r6_r7_scheduler_nomination_sources_accepted_by_options_funnel(tmp_path, monkeypatch) -> None:
    """R6/R7: scheduled scans, market-move rescans, and research ideas must reach OptionsFunnel._load."""
    import asyncio
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from zoneinfo import ZoneInfo

    desk = _require_module("stock_agent.options_desk_schedule")
    funnel_mod = _require_module("stock_agent.options_funnel")
    from stock_agent import scheduler
    from stock_agent.market_calendar import GateDecision

    et = ZoneInfo("America/New_York")
    start_et = datetime(2026, 11, 24, 10, 0, tzinfo=et)
    end_et = datetime(2026, 11, 24, 15, 50, tzinfo=et)
    monkeypatch.setattr(scheduler, "_now_et", lambda: start_et)
    monkeypatch.setattr(scheduler, "_now_utc", lambda: start_et.astimezone(timezone.utc))

    class _MemState:
        def __init__(self):
            self.data = {}

        def risk_state_get(self, key, default):
            return deepcopy(self.data.get(key, default))

        def risk_state_set(self, key, value):
            self.data[key] = deepcopy(value)

    seen_loads: list[tuple[str, str]] = []

    async def _probe_load(nomination, *, deadline):
        seen_loads.append((nomination.source, nomination.symbol))
        return None

    funnel = funnel_mod.OptionsFunnel(
        enabled=True,
        families=tuple(sorted(WAVE_1_FAMILIES)),
        load=_probe_load,
        clock=lambda: start_et.astimezone(timezone.utc),
    )

    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched.config = SimpleNamespace(OPTIONS_DESK_ENABLED=True, DATA_DIR=tmp_path, OPTIONS_MODE="defined_risk")
    sched._job_tasks = {}
    sched._shutdown = False
    sched._desk_schedule = desk.DeskSchedule(_MemState())
    sched._desk_ideas = funnel.ideas
    sched._options_window = lambda t: (start_et, end_et)
    sched._options_window_open = lambda t: start_et <= t < end_et
    sched._entries_enabled = lambda: True
    sched._option_universe = lambda: ("SPY",)
    sched.market_gate = AsyncMock(return_value=GateDecision(True, "ok"))
    sched.options = SimpleNamespace(evaluate_idea=AsyncMock(return_value=None), scan=AsyncMock(return_value=None))

    # 1. Scheduled 15m scan must reach OptionsFunnel._load (not get dropped on source name).
    scheduled_scan = sched._desk_schedule.claim(start_et, start_et, end_et)
    assert scheduled_scan is not None
    asyncio.run(sched._run_desk_scan(scheduled_scan))
    assert any(sym == "SPY" for _, sym in seen_loads), (
        "Scheduled 15m desk scan failed to reach OptionsFunnel._load (nomination.source mismatch)"
    )

    # 2. Market-move rescan and non-story research OptionIdea must also reach OptionsFunnel._load.
    seen_loads.clear()
    assert sched.request_options_rescan("spy_drop", start_et + timedelta(minutes=2)) == "queued"
    ev_scan = sched._desk_schedule.claim(start_et + timedelta(minutes=2), start_et, end_et)
    assert ev_scan is not None
    asyncio.run(sched._run_desk_scan(ev_scan))
    assert any(sym == "SPY" for _, sym in seen_loads), (
        "Market-move rescan failed to reach OptionsFunnel._load (nomination.source mismatch)"
    )

    seen_loads.clear()
    research_nom = desk.Nomination("research:th-1", "research", "AAA", "BEARISH", "research:th-1")
    assert sched.nominate_options(research_nom, start_et + timedelta(minutes=3)) == "queued"
    res_scan = sched._desk_schedule.claim(start_et + timedelta(minutes=3), start_et, end_et)
    assert res_scan is not None
    asyncio.run(sched._run_desk_scan(res_scan))
    assert any(sym == "AAA" for _, sym in seen_loads), (
        "Research OptionIdea nomination failed to reach OptionsFunnel._load (nomination.source mismatch)"
    )
    sched.options.scan.assert_not_awaited()


def test_r3_r9_reconciled_v2_credit_open_order_recomputes_positive_max_loss(tmp_path) -> None:
    """DEFECT-A-02 regression: reconciling a filled PENDING V2 credit structure must set positive payoff max_loss."""
    import asyncio
    from decimal import Decimal
    from unittest.mock import AsyncMock

    _require_module("stock_agent.options_desk_engine")
    from stock_agent.broker import BrokerOrder, BrokerPosition
    from stock_agent.options_book import KvOptionsStore, Leg, StructState, Structure
    from stock_agent.options_manager import OptionsManager
    from stock_agent.state_store import StateStore

    p95 = occ_symbol("AAA", EXPIRY_35D, "put", 95.0)
    p90 = occ_symbol("AAA", EXPIRY_35D, "put", 90.0)
    store = StateStore(tmp_path / "reconcile_v2.db")
    store.open()
    try:
        kv = KvOptionsStore(store)
        filled_order = BrokerOrder(
            id="ord-credit-1",
            client_order_id="sa-opt-open-cred1-0",
            status="filled",
            order_class="mleg",
            qty=1,
            filled_qty=1,
            legs=[
                BrokerOrder(id="lg-1", symbol=p95, side="sell", status="filled", filled_qty=1, filled_avg_price=2.20),
                BrokerOrder(id="lg-2", symbol=p90, side="buy", status="filled", filled_qty=1, filled_avg_price=1.10),
            ],
        )
        positions = [
            BrokerPosition(symbol=p95, qty=-1, avg_entry_price=2.20, market_value=-220.0, asset_class="us_option"),
            BrokerPosition(symbol=p90, qty=1, avg_entry_price=1.10, market_value=110.0, asset_class="us_option"),
        ]
        broker = AsyncMock()
        broker.get_positions = AsyncMock(return_value=positions)
        broker.get_order_by_client_id = AsyncMock(return_value=filled_order)
        broker.get_activities = AsyncMock(return_value=[])

        mgr = OptionsManager(
            broker=broker,
            store=kv,
            risk=AsyncMock(),
            snapshot=lambda: None,
            gate=AsyncMock(),
            calendar=AsyncMock(),
            market_gate=AsyncMock(),
            spot=AsyncMock(return_value=100.0),
            settings=OptionsSettings(mode="paper", engine_v2=True, desk_enabled=True),
            now=lambda: NOW_UTC,
        )
        st = Structure(
            id="cred-struct-1",
            underlying="AAA",
            strategy="put_credit_spread",
            family="put_credit_spread",
            direction="bullish",
            qty=1,
            expiry=EXPIRY_35D.isoformat(),
            legs=[
                Leg(p95, "sell", "put", 95.0, EXPIRY_35D.isoformat(), 1),
                Leg(p90, "buy", "put", 90.0, EXPIRY_35D.isoformat(), 1),
            ],
            state=StructState.PENDING.value,
            source="scan",
            opened_at=NOW_UTC.isoformat(),
            max_loss=390.0,
            limit_debit=-1.10,
            open_client_id="sa-opt-open-cred1-0",
        )
        mgr.structures.append(st)
        mgr._save()

        asyncio.run(mgr.reconcile(NOW_UTC))

        assert st.st is StructState.OPEN
        assert st.max_loss == pytest.approx(390.0), (
            f"Reconciled V2 credit spread corrupted max_loss={st.max_loss} (expected +390.0, never negative)"
        )
        assert st.net_open_ps == pytest.approx(-1.10)
        comm = mgr.commitments()
        assert len(comm) == 1 and comm[0].max_loss == Decimal("390.00")
    finally:
        store.close()


def test_r2_r6_ledger_live_equiv_unscorable_on_missing_quotes_and_clamps_sub_mid_fills(tmp_path) -> None:
    """DEFECT-D-01 regression: OptionsLedger must leave missing-quote closes NULL and clamp sub-mid paper fills."""
    ledger_mod = _require_module("stock_agent.options_ledger")
    from stock_agent.state_store import StateStore

    c100 = occ_symbol("AAA", EXPIRY_35D, "call", 100.0)
    store = StateStore(tmp_path / "ledger_r2.db")
    led = ledger_mod.OptionsLedger(store, clock=lambda: NOW_UTC)
    store.open()
    try:
        # 1. Missing mid_net/natural_net on close must mark pnl_live_equiv_usd NULL (unscorable), never paper-fees.
        sid_unscorable = led.open_structure(
            ledger_mod.StructureSpec(
                underlying="AAA",
                family="long_call",
                direction="bullish",
                idea_source="news",
                qty=1,
                legs=[ledger_mod.LegRow(c100, "call", 100.0, EXPIRY_35D, "buy", 1)],
                entry_limit_net=2.10,
                max_loss_usd=210.0,
                stage_at_entry="probation",
            ),
            ledger_mod.OrderSpec(limit_net=2.10, quote_grade="indicative", mid_net=2.00, natural_net=2.20),
            ledger_mod.SignalSnapshot(quote_grade="indicative", spot=100.0, entry_mid=2.00, entry_natural=2.20),
        )
        open_cid = led.orders(sid_unscorable)[0]["client_order_id"]
        led.order_terminal(open_cid, "filled", 1, 2.00)
        close_cid = led.prepare_order(
            sid_unscorable, "close", -2.50, {}, quote_grade="indicative", mid_net=None, natural_net=None, reason="tp"
        )
        led.order_terminal(close_cid, "filled", 1, -2.50)
        row_unscorable = next(r for r in led.closed() if r["structure_id"] == sid_unscorable)
        assert row_unscorable["pnl_live_equiv_usd"] is None, (
            f"Missing close mid/natural quote must leave pnl_live_equiv_usd=None, got {row_unscorable['pnl_live_equiv_usd']}"
        )

        # 2. Sub-mid paper fill on indicative quotes (avg_net=1.90 < mid_net=2.00, natural=2.20) must clamp to 2.10.
        sid_clamped = led.open_structure(
            ledger_mod.StructureSpec(
                underlying="AAA",
                family="long_call",
                direction="bullish",
                idea_source="news",
                qty=1,
                legs=[ledger_mod.LegRow(c100, "call", 100.0, EXPIRY_35D, "buy", 1)],
                entry_limit_net=2.10,
                max_loss_usd=210.0,
                stage_at_entry="probation",
            ),
            ledger_mod.OrderSpec(limit_net=2.10, quote_grade="indicative", mid_net=2.00, natural_net=2.20),
            ledger_mod.SignalSnapshot(quote_grade="indicative", spot=100.0, entry_mid=2.00, entry_natural=2.20),
        )
        open_cid2 = led.orders(sid_clamped)[0]["client_order_id"]
        # R6 slice rule (state_ledger_engineer): scoring needs the proved broker leg fill and
        # its quote; an order-level average alone is unscorable
        led.record_fill(ledger_mod.FillEvidence("ev-o2", open_cid2, c100, 1, 1.90, NOW_UTC))
        led.order_terminal(open_cid2, "filled", 1, 1.90,  # impossible sub-mid paper fill
                           leg_quotes={c100: (1.80, 2.20, NOW_UTC)})
        close_cid2 = led.prepare_order(
            sid_clamped, "close", -3.00, {}, quote_grade="indicative", mid_net=-3.00, natural_net=-2.80, reason="tp"
        )
        led.record_fill(ledger_mod.FillEvidence("ev-c2", close_cid2, c100, -1, 3.00, NOW_UTC))
        led.order_terminal(close_cid2, "filled", 1, -3.00, leg_quotes={c100: (2.80, 3.20, NOW_UTC)})
        row_clamped = next(r for r in led.closed() if r["structure_id"] == sid_clamped)
        assert row_clamped["pnl_live_equiv_usd"] is not None
        assert row_clamped["pnl_live_equiv_usd"] <= 78.70 + 1e-9, (
            f"Sub-mid paper fill leaked into pnl_live_equiv_usd={row_clamped['pnl_live_equiv_usd']} (expected <= 78.70)"
        )
    finally:
        store.close()


def test_r2_r6_scorecard_excludes_unscorable_closes_instead_of_falling_back_to_raw_paper_pnl() -> None:
    """DEFECT-H-01 regression: unscorable closes (pnl_live_equiv_usd=None) must never promote via raw paper P&L."""
    rep_mod = _require_module("stock_agent.options_reporting")

    base_dt = datetime(2026, 9, 1, 15, 0, tzinfo=timezone.utc)
    unscorable_rows = [
        {
            "structure_id": f"pcs-unscorable-{i}",
            "family": "put_credit_spread",
            "idea_source": "scan",
            "fill_provenance": "activity",
            "realised_usd": 120.0,
            "pnl_live_equiv_usd": None,
            "r_multiple": None,
            "max_loss_usd": 300.0,
            "opened_at": (base_dt + timedelta(days=2 * i)).isoformat(),
            "closed_at": (base_dt + timedelta(days=2 * i + 1)).isoformat(),
        }
        for i in range(32)
    ]
    verdict = rep_mod.evaluate_family_verdict_r6(
        "put_credit_spread",
        unscorable_rows,
        current_stage="probation",
        quote_grade="realtime",
        as_of=base_dt + timedelta(days=70),
    )
    assert verdict.closed_trades == 32
    assert verdict.scorable_trades == 0, (
        f"Unscorable closes (pnl_live_equiv_usd=None) were counted as scorable ({verdict.scorable_trades})"
    )
    assert verdict.verdict == "HOLD" and verdict.size_up_allowed is False
    assert verdict.effective_stage_recommendation == "probation"
    assert verdict.expectancy_r is None and verdict.lower_bound_r is None

    # A >1.05x stated max-loss breach on raw paper P&L must still PAUSE even when pnl_live_equiv_usd is None.
    breach_rows = [*unscorable_rows, {**unscorable_rows[0], "structure_id": "pcs-breach", "realised_usd": -330.0}]
    breach_verdict = rep_mod.evaluate_family_verdict_r6(
        "put_credit_spread",
        breach_rows,
        current_stage="probation",
        quote_grade="realtime",
    )
    assert breach_verdict.verdict == "PAUSE" and breach_verdict.max_loss_breach is True

    # Close card must not present raw paper P&L as a scored live-equivalent result when pnl_live_equiv is None.
    embed = rep_mod.build_option_close_embed(
        underlying="AAA",
        family="put_credit_spread",
        realized_pnl=120.0,
        pnl_live_equiv=None,
        max_loss=300.0,
        exit_reason="profit_target",
        quote_grade="indicative",
    )
    scored_field = next(f for f in embed["fields"] if "Live-Equiv" in f["name"])
    assert "unscorable" in scored_field["value"].lower(), (
        f"Unscorable close embed misrepresented paper P&L in Live-Equiv field: {scored_field['value']!r}"
    )


def test_r6_legacy_family_desk_open_and_monitor_close_records_close_quotes_for_scoring(tmp_path) -> None:
    """DEFECT-A-03 regression: legacy families closed via OptionsManager._close must record close leg quotes."""
    import asyncio
    from unittest.mock import AsyncMock

    book_mod = _require_module("stock_agent.options_ledger_book")
    from stock_agent.broker import BrokerOrder
    from stock_agent.options_book import Leg, StructState, Structure
    from stock_agent.options_manager import OptionsManager
    from stock_agent.options_policy import ExitReason
    from stock_agent.options_settings import OptionsMode
    from stock_agent.state_store import StateStore

    c100 = occ_symbol("AAA", EXPIRY_35D, "call", 100.0)
    c105 = occ_symbol("AAA", EXPIRY_35D, "call", 105.0)
    open_fill_at = NOW_UTC + timedelta(seconds=1)
    close_now = NOW_UTC + timedelta(minutes=30)
    close_fill_at = close_now + timedelta(seconds=1)

    store = StateStore(tmp_path / "legacy_close_r6.db", clock=lambda: close_now)
    book, ledger = book_mod.build_options_store(store, None, {"OPTIONS_DESK_LEDGER": "true"}, clock=lambda: close_now)
    store.open()
    book_mod.boot_options_ledger(ledger)
    try:
        close_order = BrokerOrder(
            id="ord-close-cds1",
            client_order_id="sa-opt-close-cds1-0",
            status="filled",
            order_class="mleg",
            qty=1,
            filled_qty=1,
            filled_at=close_fill_at,
            legs=[
                BrokerOrder(
                    id="cl-1",
                    symbol=c100,
                    side="sell",
                    status="filled",
                    filled_qty=1,
                    filled_avg_price=4.00,
                    filled_at=close_fill_at,
                ),
                BrokerOrder(
                    id="cl-2",
                    symbol=c105,
                    side="buy",
                    status="filled",
                    filled_qty=1,
                    filled_avg_price=1.00,
                    filled_at=close_fill_at,
                ),
            ],
        )

        async def _submit_close(body: dict) -> BrokerOrder:
            close_order.client_order_id = str(body.get("client_order_id") or close_order.client_order_id)
            return close_order

        broker = AsyncMock()
        broker.submit_raw_order = AsyncMock(side_effect=_submit_close)
        broker.get_order = AsyncMock(return_value=close_order)
        broker.get_activities = AsyncMock(return_value=[])

        mgr = OptionsManager(
            broker=broker,
            store=book,
            risk=AsyncMock(),
            snapshot=lambda: None,
            gate=AsyncMock(return_value=(True, "ok")),
            calendar=AsyncMock(),
            market_gate=AsyncMock(),
            spot=AsyncMock(return_value=104.0),
            settings=OptionsSettings(mode=OptionsMode.DEFINED_RISK, engine_v2=True, desk_enabled=True),
            now=lambda: close_now,
        )
        mgr._quotes = AsyncMock(
            return_value={
                c100: LegacyContractQuote(c100, "AAA", EXPIRY_35D, "call", 100.0, 3.90, 4.10, close_now, 500, 0.70, 0.25),
                c105: LegacyContractQuote(c105, "AAA", EXPIRY_35D, "call", 105.0, 0.90, 1.10, close_now, 500, 0.35, 0.25),
            }
        )
        mgr._wait_or_cancel = AsyncMock(return_value=close_order)
        mgr._trading_days = lambda _today, _exp: 20

        st = Structure(
            id="cds1",
            underlying="AAA",
            strategy="call_debit_spread",
            family="call_debit_spread",
            direction="bullish",
            qty=1,
            expiry=EXPIRY_35D.isoformat(),
            legs=[
                Leg(c100, "buy", "call", 100.0, EXPIRY_35D.isoformat(), 1),
                Leg(c105, "sell", "call", 105.0, EXPIRY_35D.isoformat(), 1),
            ],
            state=StructState.OPEN.value,
            source="scan",
            opened_at=NOW_UTC.isoformat(),
            entry_debit=2.00,
            net_open_ps=2.00,
            width=5.0,
            max_loss=200.0,
            certified_max_loss=200.0,
            limit_debit=2.00,
            open_client_id="sa-opt-open-cds1-0",
            open_order_id="ord-open-cds1",
            quote_grade="indicative",
            stage_at_entry="probation",
            reservation={"cash": 200.0, "options_bp": 200.0, "maintenance": 0.0},
            leg_fills=[
                {
                    "cid": "sa-opt-open-cds1-0",
                    "purpose": "open",
                    "contract": c100,
                    "qty": 1,
                    "price": 3.00,
                    "at": open_fill_at.isoformat(),
                    "proof": "order_record",
                    "slice_id": "order",
                },
                {
                    "cid": "sa-opt-open-cds1-0",
                    "purpose": "open",
                    "contract": c105,
                    "qty": -1,
                    "price": 1.00,
                    "at": open_fill_at.isoformat(),
                    "proof": "order_record",
                    "slice_id": "order",
                },
            ],
            order_quotes={
                "sa-opt-open-cds1-0": {
                    c100: [2.90, 3.10, NOW_UTC.isoformat()],
                    c105: [0.90, 1.10, NOW_UTC.isoformat()],
                }
            },
            order_grades={"sa-opt-open-cds1-0": "indicative"},
        )
        assert mgr.is_v2(st) is False  # monitor() dispatches legacy families to _close, not _close_v2
        mgr.structures.append(st)
        mgr._save()

        asyncio.run(mgr._close(st, ExitReason.PROFIT_TARGET, close_now))

        assert st.st is StructState.CLOSED
        assert st.close_client_id in st.order_quotes and set(st.order_quotes[st.close_client_id]) == {c100, c105}, (
            f"Legacy _close failed to record close order_quotes: {st.order_quotes}"
        )
        assert ledger is not None
        row = ledger.get("cds1")
        assert row["pnl_live_equiv_usd"] is not None, (
            f"Legacy desk trade closed via _close scored NULL ({row['live_equiv_reason']})"
        )
    finally:
        store.close()

