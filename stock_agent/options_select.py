"""Contract selection per family (INTERFACES.md §7). Pure: no I/O, no clock.

The four legacy families go through ``options_policy.build_proposal`` unchanged
(exact parity); ``legacy_selection`` wraps the result. New families use the
K tables in ``options_tables``. Vol, event and trend *predicates* belong to
the entry proof (slice F); selection checks structure, quotes, liquidity,
delta bands, prices, friction and the condor universe.

Signs: every ``*_ps`` price is per share, + = debit paid, - = credit received.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import ROUND_FLOOR, Decimal

from stock_agent.options_families import INDEX_HEDGE_UNDERLYINGS, Family, View
from stock_agent.options_payoff import MULTIPLIER, PayoffResult, payoff
from stock_agent.options_policy import (
    ContractQuote, Direction, Proposal, Rejection, Strategy, build_proposal, quote_problem,
)
from stock_agent.options_registry import REGISTRY, FamilySpec
from stock_agent.options_settings import OptionsSettings
from stock_agent.options_structs import LegSpec, QuoteGrade, weakest
from stock_agent.options_tables import (
    CONDOR_ETFS, CONDOR_MAX_LEG_SPREAD, CROSS_LEG_SKEW_S, EXITS, FEE_PER_CONTRACT, FRICTION_MAX_FRAC,
    MIN_HOLD_SESSIONS_BEYOND_EXIT, SelectionRule,
)

TradingDays = Callable[[date, date], "int | None"]


@dataclass(frozen=True)
class VolInputs:
    """Normalised by slice E: decimals (3 vol points = 0.03), put delta negative."""

    asof: datetime
    iv_pct_1y: float | None = None
    iv30: float | None = None
    hv20: float | None = None
    fcst_atm_iv: float | None = None
    implied_earn_move: float | None = None
    hist_earn_move: float | None = None
    ex_ern_iv20: float | None = None
    ex_ern_iv60: float | None = None
    avg_opt_vol_20d: float | None = None
    next_earn: date | None = None
    next_earn_tod: str | None = None


@dataclass(frozen=True)
class ChainView:
    underlying: str
    spot: float
    spot_at: datetime
    today: date
    quotes: Mapping[str, ContractQuote]  # OCC -> quote
    vol: VolInputs | None = None
    verified_pm_cash_legs: frozenset[str] = frozenset()

    @property
    def expiries(self) -> tuple[date, ...]:
        return tuple(sorted({q.expiry for q in self.quotes.values()}))


@dataclass(frozen=True)
class SelectionRequest:
    family: Family
    view: View
    chain: ChainView
    now: datetime
    settings: OptionsSettings
    trading_days: TradingDays
    conviction: int | None = None  # legacy families only
    max_loss_cap: float | None = None  # dollars per unit, optional pre-filter
    track: str | None = None  # straddle/strangle: "event" | "cheap"
    event_date: date | None = None  # event track: confirmed release date
    protected_shares: int = 0  # protective put
    condor_universe: frozenset[str] | None = None  # F's dated top-10 ranking; None = ETFs only
    event_move: float | None = None  # event track: H, median historical abs move as a fraction of spot
    vol_forecast: float | None = None  # cheap desk track: matched 20-session ex-earnings forecast
    require_matched_forecast: bool = False  # desk proof must never fall back to the chain's generic forecast
    greeks_authority: str = "orats"  # broker-native models require an explicit typed authority
    realtime_only: bool = False
    fee_per_leg: Decimal | None = None  # dated all-in USD upper bound, per leg per side
    expiry_before: date | None = None  # strict single-calendar cutoff for the actual selected legs
    cash_settled_index: str | None = None  # verified broker capability; not a user-supplied symbol
    rv30_proxy: float | None = None  # distinct native RV authority; never an ORATS forecast
    max_friction_fraction: Decimal | None = None  # session-anchored broker risk profile, otherwise standard
    connection_epoch: int | None = None


@dataclass(frozen=True)
class Selection:
    family: Family
    underlying: str
    legs: tuple[LegSpec, ...]
    expiry: date
    mid_ps: float
    natural_ps: float
    limit_ps: float
    ladder_ps: tuple[float, ...]  # rungs, signed, worst (most debit / least credit) last
    payoff: PayoffResult  # at the worst rung: the sizing ceiling
    grade: QuoteGrade
    spot: float
    greeks: Mapping[str, float] = field(default_factory=dict)  # per unit, per share-equivalent delta
    policy_version: str = ""
    expected_friction_usd: float = 0.0
    target_profit_usd: float | None = None
    proposal: Proposal | None = None  # legacy families: the exact 691e98a proposal
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectReject:
    family: Family
    underlying: str
    reason: str  # bounded code
    detail: str = ""


REASONS = frozenset({
    "not_registered", "not_wave1", "legacy_rejected", "no_spot", "no_expiry", "illiquid", "wide_leg",
    "needs_greeks", "no_strikes", "credit_floor", "max_debit", "reward_risk", "net_delta", "entry_friction",
    "condor_universe", "index_only", "unbounded", "max_loss_cap", "quote_skew", "no_event", "vol_unavailable", "event_move_unavailable",
    "fees_unavailable", "realtime_quotes_required", "native_authority_required", "risk_tier_unavailable",
    "breakeven_beyond_move",
    "strangle_not_cheaper", "no_shares", "debit_vs_notional", "view_mismatch",
})


def _rej(req: SelectionRequest, reason: str, detail: str = "") -> SelectReject:
    assert reason in REASONS, reason
    return SelectReject(req.family, req.chain.underlying, reason, detail)


def _round_up_cent(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


# ------------------------------------------------------------------ legacy four
_LEGACY_SHAPE = {
    Family.LONG_CALL: ("single", Direction.BULLISH), Family.LONG_PUT: ("single", Direction.BEARISH),
    Family.CALL_DEBIT_SPREAD: ("spread", Direction.BULLISH), Family.PUT_DEBIT_SPREAD: ("spread", Direction.BEARISH),
}
_LEGACY_FAMILY = {Strategy.LONG_CALL: Family.LONG_CALL, Strategy.LONG_PUT: Family.LONG_PUT,
                  Strategy.BULL_CALL_SPREAD: Family.CALL_DEBIT_SPREAD, Strategy.BEAR_PUT_SPREAD: Family.PUT_DEBIT_SPREAD}


def legacy_ladder(prop: Proposal, s: OptionsSettings) -> list[float]:
    """Byte-for-byte the 691e98a ``OptionsManager._open_ladder``."""
    cap = prop.natural_debit
    if prop.width is not None:
        cap = min(cap, prop.width / (1.0 + s.min_reward_risk))
    out: list[float] = []
    for frac in (s.limit_slippage_frac, 0.6, 1.0):
        px = prop.mid_debit + max(prop.natural_debit - prop.mid_debit, 0.0) * frac
        px = min(round(px + 0.004999, 2), round(cap, 2))
        if px > 0 and (not out or px > out[-1]):
            out.append(px)
    if prop.limit_debit not in out and prop.limit_debit <= cap:
        out = sorted(set(out) | {prop.limit_debit})
    return out


def legacy_selection(prop: Proposal, chain: Mapping[str, ContractQuote], s: OptionsSettings) -> Selection:
    """Wrap a legacy Proposal. The ladder and sizing ceiling are the 691e98a ones."""
    fam = _LEGACY_FAMILY[prop.strategy]
    ladder = tuple(legacy_ladder(prop, s)) or (prop.limit_debit,)
    worst = max(ladder + (prop.limit_debit,))
    grades = [chain[leg.symbol].grade if leg.symbol in chain else QuoteGrade.UNAVAILABLE for leg in prop.legs]
    return Selection(
        family=fam, underlying=prop.underlying, legs=prop.legs, expiry=prop.expiry, mid_ps=prop.mid_debit,
        natural_ps=prop.natural_debit, limit_ps=prop.limit_debit, ladder_ps=ladder,
        payoff=payoff(prop.legs, worst), grade=weakest(grades), spot=prop.spot,
        greeks={} if prop.delta is None else {"delta": prop.delta},
        policy_version=REGISTRY[fam].policy_version, proposal=prop, notes=prop.notes)


def _legacy(req: SelectionRequest) -> Selection | SelectReject:
    shape, direction = _LEGACY_SHAPE[req.family]
    want = {Family.LONG_CALL: View.BULLISH, Family.CALL_DEBIT_SPREAD: View.BULLISH}.get(req.family, View.BEARISH)
    if req.view is not want:
        return _rej(req, "view_mismatch")
    out = build_proposal(
        underlying=req.chain.underlying, direction=direction, conviction=req.conviction or 0,
        spot=req.chain.spot, chain=list(req.chain.quotes.values()), today=req.chain.today, now=req.now,
        s=req.settings, trading_days=req.trading_days, shapes=(shape,))
    if isinstance(out, Rejection):
        return _rej(req, "legacy_rejected", out.reason)
    if req.realtime_only and not _skew_ok([req.chain.quotes[leg.symbol] for leg in out.legs], gateway=True):
        return _rej(req, "quote_skew")
    return legacy_selection(out, req.chain.quotes, req.settings)


# ------------------------------------------------------------------ helpers for new families
def _pick_expiries(req: SelectionRequest, lo: int, hi: int, target: int) -> list[date]:
    s = req.settings
    out: list[tuple[int, date]] = []
    for exp in req.chain.expiries:
        dte = (exp - req.chain.today).days
        if dte < lo or dte > hi:
            continue
        td = req.trading_days(req.chain.today, exp)
        if td is None or td <= s.exit_trading_days_before_expiry + MIN_HOLD_SESSIONS_BEYOND_EXIT:
            continue
        out.append((abs(dte - target), exp))
    return [e for _, e in sorted(out)]  # nearest target first, ties earlier


def _side(req: SelectionRequest, exp: date, kind: str) -> list[ContractQuote]:
    return sorted((q for q in req.chain.quotes.values() if q.expiry == exp and q.type == kind),
                  key=lambda q: q.strike)


def _leg_ok(q: ContractQuote, req: SelectionRequest, *, short_or_wing: bool) -> str | None:
    bad = quote_problem(q, req.now, req.settings)
    if bad:
        return "wide_leg" if "spread" in bad else "illiquid"
    if short_or_wing and q.open_interest is None:
        return "illiquid"  # new families need OI present on shorts and wings
    if not short_or_wing and q.open_interest is None and (q.volume is None or q.volume < 20):
        return "illiquid"
    return None


def _has_greeks(q: ContractQuote, spec: FamilySpec, req: SelectionRequest) -> bool:
    if q.delta is None:
        return False
    if req.greeks_authority != "orats" and (
            not math.isfinite(q.delta) or not -1 <= q.delta <= 1 or q.iv is None or not math.isfinite(q.iv) or q.iv <= 0
            or any(v is None or not math.isfinite(v) for v in (q.gamma, q.theta, q.vega))):
        return False
    return not spec.needs_greeks or q.greeks_source == req.greeks_authority


def _skew_ok(qs: Sequence[ContractQuote], *, gateway: bool = False) -> bool:
    if gateway:
        if not qs or len({q.connection_epoch for q in qs}) != 1:
            return False
        times = [at for q in qs for at in (q.bid_gateway_observed_at, q.ask_gateway_observed_at) if at is not None]
        return len(times) == 2 * len(qs) and (max(times) - min(times)).total_seconds() <= CROSS_LEG_SKEW_S
    ts = [q.quote_at for q in qs if q.quote_at is not None]
    return len(ts) == len(qs) and (max(ts) - min(ts)).total_seconds() <= CROSS_LEG_SKEW_S


def _prices(pairs: Sequence[tuple[LegSpec, ContractQuote]]) -> tuple[float, float]:
    mid = sum(leg.sign * leg.ratio * q.mid for leg, q in pairs)  # type: ignore[operator]
    natural = sum(leg.ratio * (q.ask if leg.sign > 0 else -q.bid) for leg, q in pairs)  # type: ignore[operator]
    return round(mid, 4), round(natural, 4)


def _ladder(mid: float, natural: float, frac: float, worst_allowed: float | None) -> tuple[float, ...]:
    """Signed rungs from near mid toward natural; never worse than ``worst_allowed``."""
    out: list[float] = []
    for f in (frac, 0.6, 1.0):
        px = _round_up_cent(mid + max(natural - mid, 0.0) * f)
        if worst_allowed is not None:
            px = min(px, worst_allowed)
        if not out or px > out[-1] + 1e-9:
            out.append(round(px, 2))
    return tuple(out)


def _leg(q: ContractQuote, side: str) -> LegSpec:
    return LegSpec(q.symbol, side, q.type, q.strike, q.expiry)


def _friction(pairs: Sequence[tuple[LegSpec, ContractQuote]], fee_per_leg: Decimal | None = None) -> float:
    half = sum(leg.ratio * (q.ask - q.bid) / 2 for leg, q in pairs)  # type: ignore[operator]
    contracts = sum(leg.ratio for leg, _ in pairs)
    if fee_per_leg is None:
        return round(2 * half * MULTIPLIER + 2 * FEE_PER_CONTRACT * contracts, 2)
    # Do not round an IBKR fee bound down at the friction boundary.
    return 2 * half * MULTIPLIER + float(2 * fee_per_leg * contracts)


def _target(rule: SelectionRule, worst: float, po: PayoffResult) -> float | None:
    if rule.target_profit_of == "credit":
        return round(rule.target_profit_frac * max(-worst, 0.0) * MULTIPLIER, 2)
    if rule.target_profit_of == "debit":
        return round(rule.target_profit_frac * max(worst, 0.0) * MULTIPLIER, 2)
    if po.max_profit is None:
        return None
    return round(rule.target_profit_frac * po.max_profit, 2)


def _greeks(pairs: Sequence[tuple[LegSpec, ContractQuote]]) -> dict[str, float]:
    if any(q.delta is None for _, q in pairs):
        return {}
    return {"delta": round(sum(leg.sign * leg.ratio * q.delta for leg, q in pairs), 4)}  # type: ignore[misc]


@dataclass(frozen=True)
class _Cand:
    key: tuple
    pairs: tuple[tuple[LegSpec, ContractQuote], ...]
    worst_allowed: float | None  # signed cap on the limit


def _finish(req: SelectionRequest, spec: FamilySpec, rule: SelectionRule, cands: list[_Cand],
            first_fail: list[str]) -> Selection | SelectReject:
    """Price candidates in key order; return the first that passes every price gate."""
    fails: list[str] = list(first_fail)
    for c in sorted(cands, key=lambda c: c.key):
        qs = [q for _, q in c.pairs]
        if not _skew_ok(qs, gateway=req.realtime_only):
            fails.append("quote_skew")
            continue
        legs = tuple(leg for leg, _ in c.pairs)
        mid, natural = _prices(c.pairs)
        ladder = _ladder(mid, natural, req.settings.limit_slippage_frac, c.worst_allowed)
        worst = ladder[-1]
        if c.worst_allowed is not None and _round_up_cent(mid) > c.worst_allowed + 1e-9:
            fails.append("credit_floor" if spec.credit else "max_debit")
            continue
        if spec.credit and worst >= 0:
            fails.append("credit_floor")
            continue
        if not spec.credit and worst <= 0:
            fails.append("max_debit")
            continue
        po = payoff(legs, worst)
        if not po.bounded:
            fails.append("unbounded")
            continue
        if req.max_loss_cap is not None and po.max_loss > req.max_loss_cap:
            fails.append("max_loss_cap")
            continue
        if rule.max_debit_notional_frac is not None:
            notional = req.protected_shares * req.chain.spot
            if worst * MULTIPLIER * max(req.protected_shares // 100, 1) > rule.max_debit_notional_frac * notional:
                fails.append("debit_vs_notional")
                continue
        friction = _friction(c.pairs, req.fee_per_leg)
        target = _target(rule, worst, po)
        friction_frac = float(req.max_friction_fraction) if req.max_friction_fraction is not None else FRICTION_MAX_FRAC
        if target is None or target <= 0 or friction > friction_frac * target + 1e-9:
            fails.append("entry_friction")
            continue
        return Selection(
            family=spec.family, underlying=req.chain.underlying, legs=legs, expiry=po.first_expiry,
            mid_ps=mid, natural_ps=natural, limit_ps=ladder[0], ladder_ps=ladder, payoff=po,
            grade=weakest(q.grade for q in qs), spot=req.chain.spot, greeks=_greeks(c.pairs),
            policy_version=spec.policy_version, expected_friction_usd=friction, target_profit_usd=target)
    reason = fails[0] if fails else "no_strikes"
    return _rej(req, reason, ",".join(dict.fromkeys(fails)))


# ------------------------------------------------------------------ new families
def _credit_vertical(req, spec, rule, exp, kind, fails) -> list[_Cand]:
    legs = _side(req, exp, kind)
    spot = req.chain.spot
    out: list[_Cand] = []
    for sq in legs:
        if not _has_greeks(sq, spec, req):
            fails.append("needs_greeks")
            continue
        if not rule.short.contains(sq.delta):
            continue
        if (bad := _leg_ok(sq, req, short_or_wing=True)):
            fails.append(bad)
            continue
        wings = [w for w in legs if (w.strike < sq.strike if kind == "put" else w.strike > sq.strike)]
        for wq in wings:
            width = abs(sq.strike - wq.strike)
            if width > rule.max_width_pct * spot + 1e-9 or width > rule.max_width_abs + 1e-9:
                continue
            if not _has_greeks(wq, spec, req):
                fails.append("needs_greeks")
                continue
            if abs(wq.delta) > rule.wing_max_delta + 1e-9 or abs(sq.delta) - abs(wq.delta) < rule.min_delta_gap - 1e-9:
                continue
            if (bad := _leg_ok(wq, req, short_or_wing=True)):
                fails.append(bad)
                continue
            pairs = ((_leg(sq, "sell"), sq), (_leg(wq, "buy"), wq))
            cap = -round(rule.min_credit_frac * width, 2)
            key = ((exp - req.chain.today).days, rule.short.dist(sq.delta), width, (sq.symbol, wq.symbol))
            out.append(_Cand(key, pairs, cap))
    return out


def _condor(req, spec, rule, exp, fails) -> list[_Cand]:
    puts, calls = _side(req, exp, "put"), _side(req, exp, "call")
    spot = req.chain.spot

    def ok(q):
        if not _has_greeks(q, spec, req):
            fails.append("needs_greeks")
            return False
        if (bad := _leg_ok(q, req, short_or_wing=True)):
            fails.append(bad)
            return False
        if q.ask - q.bid > CONDOR_MAX_LEG_SPREAD + 1e-9:
            fails.append("wide_leg")
            return False
        return True

    def greeks_ok(q):
        if _has_greeks(q, spec, req):
            return True
        fails.append("needs_greeks")  # missing or non-ORATS greeks are a greeks reject, not "no strikes"
        return False

    sp = [q for q in puts if greeks_ok(q) and rule.short.contains(q.delta) and q.strike < spot and ok(q)]
    sc = [q for q in calls if greeks_ok(q) and rule.short.contains(q.delta) and q.strike > spot and ok(q)]
    out: list[_Cand] = []
    for ps, cs in itertools.product(sp, sc):
        for pl in puts:
            width = ps.strike - pl.strike
            if width <= 0 or width > rule.max_width_pct * spot + 1e-9 or width > rule.max_width_abs + 1e-9:
                continue
            cl = next((c for c in calls if abs(c.strike - (cs.strike + width)) < 1e-6), None)
            if cl is None or not ok(pl) or not ok(cl):
                continue
            if abs(pl.delta) >= abs(ps.delta) or abs(cl.delta) >= abs(cs.delta):
                continue
            pairs = ((_leg(pl, "buy"), pl), (_leg(ps, "sell"), ps), (_leg(cs, "sell"), cs), (_leg(cl, "buy"), cl))
            net_delta = sum(leg.sign * q.delta for leg, q in pairs)
            if abs(net_delta) > rule.max_net_delta + 1e-9:
                fails.append("net_delta")
                continue
            cap = -round(rule.min_credit_frac * width, 2)
            key = ((exp - req.chain.today).days, rule.short.dist(ps.delta) + rule.short.dist(cs.delta), width,
                   tuple(q.symbol for _, q in pairs))
            out.append(_Cand(key, pairs, cap))
    return out


def _long_vol(req, spec, rule, exp, fails, *, straddle: bool) -> list[_Cand]:
    puts, calls = _side(req, exp, "put"), _side(req, exp, "call")
    spot = req.chain.spot
    out: list[_Cand] = []
    for c in calls:
        if not _has_greeks(c, spec, req):
            fails.append("needs_greeks")
            continue
        if not rule.long.contains(c.delta):
            continue
        for p in puts:
            if straddle and abs(p.strike - c.strike) > 1e-6:
                continue
            if not straddle and not (p.strike < spot < c.strike):
                continue
            if not _has_greeks(p, spec, req):
                fails.append("needs_greeks")
                continue
            if not rule.long.contains(p.delta):
                continue
            bad = _leg_ok(c, req, short_or_wing=False) or _leg_ok(p, req, short_or_wing=False)
            if bad:
                fails.append(bad)
                continue
            pairs = ((_leg(c, "buy"), c), (_leg(p, "buy"), p))
            cap = None
            if req.track == "cheap":
                f = req.rv30_proxy if req.rv30_proxy is not None else req.vol_forecast
                if f is None and not req.require_matched_forecast and req.chain.vol:
                    f = req.chain.vol.fcst_atm_iv
                if f is None or not math.isfinite(f) or f <= 0:
                    fails.append("vol_unavailable")
                    continue
                move = Decimal(str(spot)) * Decimal(str(f)) * (Decimal(10) / Decimal(252)).sqrt()
                if req.rv30_proxy is not None and req.fee_per_leg is not None:
                    move -= 2 * req.fee_per_leg / MULTIPLIER  # include both legs' opening fees in worst debit
                cap = _floor_cent(move)
            else:
                h = req.event_move
                if h is None or not math.isfinite(h) or not 0 < h <= 1:
                    fails.append("event_move_unavailable")
                    continue
                move = Decimal(str(spot)) * Decimal(str(h))
                # playbook long_vol_event_v1: H >= 1.05 C, C = worst debit incl. modeled fees / spot
                fee = req.fee_per_leg if req.fee_per_leg is not None else Decimal(str(FEE_PER_CONTRACT))
                cap = _floor_cent(move / Decimal("1.05") - 2 * fee / MULTIPLIER)
            # both expiry breakevens must sit inside the move: strike offset + debit <= move
            spot_d = Decimal(str(spot))
            offset = max(Decimal(str(c.strike)) - spot_d, spot_d - Decimal(str(p.strike)), Decimal(0))
            be_cap = _floor_cent(move - offset)
            cap = be_cap if cap is None else min(cap, be_cap)
            if cap <= 0:
                fails.append("breakeven_beyond_move")
                continue
            if not straddle:
                straddle_debit = _straddle_debit(req, exp)
                if straddle_debit is not None:
                    lim = _floor_cent(Decimal(str(rule.strangle_vs_straddle_max)) * straddle_debit)
                    cap = lim if cap is None else min(cap, lim)
            key = ((exp - req.chain.today).days, rule.long.dist(c.delta) + rule.long.dist(p.delta),
                   abs(c.strike - p.strike), (c.symbol, p.symbol))
            out.append(_Cand(key, pairs, cap))
    return out


def _floor_cent(value: Decimal) -> float:
    return float(value.quantize(Decimal(".01"), rounding=ROUND_FLOOR))


def _straddle_debit(req: SelectionRequest, exp: date) -> Decimal | None:
    """Mid debit of the nearest-ATM straddle on the same expiry, when both legs quote."""
    calls = {q.strike: q for q in _side(req, exp, "call")}
    puts = {q.strike: q for q in _side(req, exp, "put")}
    common = sorted(set(calls) & set(puts), key=lambda k: (abs(k - req.chain.spot), k))
    for k in common:
        c, p = calls[k], puts[k]
        bounds = (c.bid, c.ask, p.bid, p.ask)
        if c.mid is not None and p.mid is not None:
            return sum(Decimal(str(v)) for v in bounds) / 2
    return None


def _protective_put(req, spec, rule, exp, fails) -> list[_Cand]:
    out: list[_Cand] = []
    for p in _side(req, exp, "put"):
        if p.delta is None:
            fails.append("needs_greeks")
            continue
        if not rule.long.contains(p.delta) or p.strike < rule.min_strike_frac * req.chain.spot - 1e-9:
            continue
        if (bad := _leg_ok(p, req, short_or_wing=False)):
            fails.append(bad)
            continue
        key = ((exp - req.chain.today).days, rule.long.dist(p.delta), 0.0, (p.symbol,))
        out.append(_Cand(key, ((_leg(p, "buy"), p),), None))
    return out


def _index_hedge(req, spec, rule, exp, fails) -> list[_Cand]:
    puts = _side(req, exp, "put")
    spot = req.chain.spot
    out: list[_Cand] = []
    for lp in puts:
        if lp.delta is None:
            fails.append("needs_greeks")
            continue
        if not rule.long.contains(lp.delta) or (bad := _leg_ok(lp, req, short_or_wing=False)):
            continue
        for sp in puts:
            width = lp.strike - sp.strike
            if width < rule.min_width_pct * spot - 1e-9 or width > rule.max_width_pct * spot + 1e-9:
                continue
            if sp.delta is None or not rule.short.contains(sp.delta):
                continue
            if (bad := _leg_ok(sp, req, short_or_wing=True)):
                fails.append(bad)
                continue
            cap = round(rule.max_debit_frac * width, 2)
            key = ((exp - req.chain.today).days, rule.long.dist(lp.delta) + rule.short.dist(sp.delta), width,
                   (lp.symbol, sp.symbol))
            out.append(_Cand(key, ((_leg(lp, "buy"), lp), (_leg(sp, "sell"), sp)), cap))
    return out


def _fresh_gateway(at: datetime | None, now: datetime, max_age_s: float) -> bool:
    return (at is not None and at.utcoffset() is not None and now.utcoffset() is not None
            and 0 <= (now - at).total_seconds() <= min(max_age_s, 30))


def realtime_leg(q: ContractQuote, now: datetime, max_age_s: float) -> bool:
    bid, ask = q.bid_gateway_observed_at, q.ask_gateway_observed_at
    return (
        q.grade == QuoteGrade.REALTIME and q.market_data_type == 1 and q.quote_clock_source == "ibkr_gateway"
        and q.initial_cache_cleared is True and q.exchange_observed_at is None
        and type(q.connection_epoch) is int and q.connection_epoch >= 0
        and type(q.subscription_epoch) is int and q.subscription_epoch >= 0
        and _fresh_gateway(bid, now, max_age_s) and _fresh_gateway(ask, now, max_age_s)
        and _fresh_gateway(q.underlying_gateway_observed_at, now, max_age_s)
        and _fresh_gateway(q.greeks_gateway_observed_at, now, max_age_s)
        and bid is not None and ask is not None and q.quote_at == min(bid, ask)
        and q.bid is not None and q.ask is not None and math.isfinite(q.bid) and math.isfinite(q.ask)
    )


def select(req: SelectionRequest) -> Selection | SelectReject:
    spec = REGISTRY.get(req.family)
    if spec is None:
        return _rej(req, "not_registered")
    if req.chain.spot is None or req.chain.spot <= 0:
        return _rej(req, "no_spot")
    if req.realtime_only:
        if not isinstance(req.fee_per_leg, Decimal) or not req.fee_per_leg.is_finite() or req.fee_per_leg <= 0:
            return _rej(req, "fees_unavailable")
        if req.max_friction_fraction is not None and (
            not req.max_friction_fraction.is_finite() or not 0 < req.max_friction_fraction <= Decimal(".25")
        ):
            return _rej(req, "entry_friction", "invalid risk-profile ceiling")
        quotes = {
            key: q for key, q in req.chain.quotes.items()
            if realtime_leg(q, req.now, req.settings.max_quote_age_s)
            and (req.connection_epoch is None or q.connection_epoch == req.connection_epoch)
            and q.underlying == req.chain.underlying
            and (
                req.cash_settled_index != req.chain.underlying
                or key in req.chain.verified_pm_cash_legs and q.xsp_settlement_verified is True
            )
        }
        if not quotes:
            return _rej(req, "realtime_quotes_required")
        req = replace(req, chain=replace(req.chain, quotes=quotes))
    if spec.legacy:
        return _legacy(req)
    if spec.wave != 1 or spec.selection is None:
        return _rej(req, "not_wave1")
    if req.view not in spec.views:
        return _rej(req, "view_mismatch")
    rule = spec.selection
    f = req.family
    und = req.chain.underlying.upper()
    if f is Family.INDEX_PUT_HEDGE and und not in INDEX_HEDGE_UNDERLYINGS:
        return _rej(req, "index_only")
    condors = {req.cash_settled_index} if req.cash_settled_index is not None else (
        CONDOR_ETFS | (req.condor_universe or frozenset())
    )
    if f is Family.IRON_CONDOR and und not in condors:
        return _rej(req, "condor_universe")
    if f is Family.PROTECTIVE_PUT and req.protected_shares < 100:
        return _rej(req, "no_shares")

    lo, hi, target = rule.min_dte, rule.max_dte, rule.target_dte
    if f in (Family.LONG_STRADDLE, Family.LONG_STRANGLE):
        if req.track not in ("event", "cheap"):
            return _rej(req, "no_event", "track must be event or cheap")
        if req.track == "event":
            if req.event_date is None:
                return _rej(req, "no_event")
            lo, hi, target = rule.event_min_dte, rule.event_max_dte, rule.event_min_dte
    expiries = _pick_expiries(req, lo, hi, target)
    if req.expiry_before is not None:
        expiries = [e for e in expiries if e < req.expiry_before]
    if f in (Family.LONG_STRADDLE, Family.LONG_STRANGLE) and req.track == "event":
        need = rule.event_sessions_after or 0
        expiries = sorted(
            (e for e in expiries if e > req.event_date and (req.trading_days(req.event_date, e) or 0) >= need),
            key=lambda e: e)  # earliest eligible expiry after the release
    if not expiries:
        return _rej(req, "no_expiry", f"no expiry in {lo}-{hi} days")

    fails: list[str] = []
    for exp in expiries:  # nearest target first; the first expiry with a passing package wins
        if f is Family.PUT_CREDIT_SPREAD:
            cands = _credit_vertical(req, spec, rule, exp, "put", fails)
        elif f is Family.CALL_CREDIT_SPREAD:
            cands = _credit_vertical(req, spec, rule, exp, "call", fails)
        elif f is Family.IRON_CONDOR:
            cands = _condor(req, spec, rule, exp, fails)
        elif f is Family.LONG_STRADDLE:
            cands = _long_vol(req, spec, rule, exp, fails, straddle=True)
        elif f is Family.LONG_STRANGLE:
            cands = _long_vol(req, spec, rule, exp, fails, straddle=False)
        elif f is Family.PROTECTIVE_PUT:
            cands = _protective_put(req, spec, rule, exp, fails)
        else:
            cands = _index_hedge(req, spec, rule, exp, fails)
        if not cands:
            continue
        out = _finish(req, spec, rule, cands, [])
        if isinstance(out, Selection):
            return out
        fails.append(out.reason)
    return _rej(req, fails[0] if fails else "no_strikes", ",".join(dict.fromkeys(fails)))


def selection_max_loss_cap(budget_usd: float, leg_ratios: Sequence[int], *,
                           fee_per_contract: float = FEE_PER_CONTRACT, buffer_per_leg: float = 5.0) -> float:
    """Raw payoff cap for one lot: the R3 budget less B's cost buffer, which is the larger of
    modeled round-trip fees and $5 per contract-leg. B still does the final full-cost check;
    ``_finish`` keeps trying narrower candidates when a wider one exceeds this cap."""
    n = sum(leg_ratios)
    buffer = max(2 * fee_per_contract * n, buffer_per_leg * n)
    return round(max(budget_usd - buffer, 0.0), 2)


def planned_stop_loss(selection: Selection, lots: int, round_trip_fee: Decimal,
                      *, rung: float | None = None, settings: OptionsSettings | None = None) -> Decimal | None:
    """All-in planned loss at a feasible registered stop, not certified gap risk."""
    rule = EXITS.get(selection.family)
    legacy_frac = settings.loss_limit_frac if settings is not None and selection.family in _LEGACY_SHAPE else None
    if lots < 1 or not round_trip_fee.is_finite() or round_trip_fee <= 0:
        return None
    cap: Decimal | None = None
    amounts = selection.ladder_ps if rung is None else (rung,)
    for px in amounts:
        entry = Decimal(str(px)) * MULTIPLIER
        if entry < 0 and rule is not None and rule.stop_buyback_mult is not None:
            # The credit payoff's loss plus opening credit gives the maximum
            # structurally feasible buyback cost of this defined-risk package.
            if not selection.payoff.bounded:
                return None
            close_cap = Decimal(str(round(selection.payoff.max_loss, 8))) - (
                Decimal(str(selection.ladder_ps[-1])) * MULTIPLIER
            )
            trigger = -entry * Decimal(str(rule.stop_buyback_mult))
            if trigger > close_cap:
                return None
            loss = trigger + entry
        elif entry > 0 and (stop_frac := rule.stop_frac if rule is not None else legacy_frac) is not None:
            if not 0 < stop_frac <= 1:
                return None
            loss = entry * Decimal(str(stop_frac))
        else:
            return None
        all_in = loss * lots + round_trip_fee
        cap = all_in if cap is None else max(cap, all_in)
    return cap
