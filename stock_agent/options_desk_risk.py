"""Deterministic Wave 1 risk policy. Prices and P&L in USD; percentages are fractions."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from stock_agent.ibkr_options_risk import IbkrTier, TierAnchor, TierPolicy
from stock_agent.options_desk_stress import Dividend, leg_greeks, with_risk_iv
from stock_agent.options_desk_stress import StressLeg as StressLeg
from stock_agent.options_desk_stress import american_mark, infer_iv

if TYPE_CHECKING:
    from stock_agent.options_select import ChainView, Selection

D = Decimal
ZERO = D(0)
HARD_TOTAL = D(".25")
HARD_STRUCTURES = 24
HARD_TRADE = D(".03")
HARD_SESSION_RISK = D(".05")
HARD_SESSION_COUNT = 8
ROLLING_SESSIONS = 20
PAUSE_SESSIONS = 5
ASSIGNMENT_ISSUER = D(".25")
ASSIGNMENT_TOTAL = D(".40")


def decimal(value: object) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("boolean is not a risk input")
    result = D(str(value))
    if not result.is_finite():
        raise ValueError("nonfinite risk input")
    return result


@dataclass(frozen=True)
class RiskProfile:
    total_loss: Decimal = D(".20")
    structures: int = 20
    probation_trade: Decimal = D(".01")
    promoted_trade: Decimal = D(".02")
    session_risk: Decimal = D(".04")
    session_count: int = 6
    probation_session_count: int = 3
    issuer: Decimal = D(".03")
    sector: Decimal = D(".06")
    expiry_week: Decimal = D(".08")
    earnings_total: Decimal = D(".03")
    earnings_issuer: Decimal = D(".01")
    session_loss: Decimal = D(".02")
    rolling_probation: Decimal = D(".04")
    rolling_pause: Decimal = D(".07")
    pause_sessions: int = PAUSE_SESSIONS
    assignment_issuer: Decimal = ASSIGNMENT_ISSUER
    assignment_total: Decimal = ASSIGNMENT_TOTAL

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(field.default, int):
                if type(value) is not int or value < 1:
                    raise ValueError(f"invalid desk limit: {field.name}")
            elif not isinstance(value, Decimal) or not value.is_finite() or not ZERO < value <= 1:
                raise ValueError(f"invalid desk limit: {field.name}")
        if (self.total_loss > HARD_TOTAL or self.structures > HARD_STRUCTURES
                or max(self.probation_trade, self.promoted_trade) > HARD_TRADE
                or self.session_risk > HARD_SESSION_RISK
                or max(self.session_count, self.probation_session_count) > HARD_SESSION_COUNT
                or self.rolling_probation > self.rolling_pause or self.pause_sessions < PAUSE_SESSIONS
                or self.assignment_issuer > ASSIGNMENT_ISSUER or self.assignment_total > ASSIGNMENT_TOTAL):
            raise ValueError("desk limit exceeds hard ceiling or brake ordering")

    def tightened(self, values: Mapping[str, object]) -> "RiskProfile":
        """Only lower an approved limit. Reject bad input rather than silently loosening it."""
        limits = {f.name for f in fields(self)}
        changes: dict[str, Decimal | int] = {}
        for name, raw in values.items():
            if name not in limits:
                raise ValueError(f"unknown desk limit: {name}")
            if raw is None:
                continue
            current = getattr(self, name)
            value = decimal(raw)
            tightens = value >= current if name == "pause_sessions" else ZERO < value <= current
            if not tightens or (isinstance(current, int) and value != value.to_integral_value()):
                raise ValueError(f"desk limit may only tighten: {name}")
            changes[name] = int(value) if isinstance(current, int) else value
        return replace(self, **changes)

    def trade_limit(self, *, probation: bool, family_limit: Decimal) -> Decimal:
        if not family_limit.is_finite() or not ZERO < family_limit <= HARD_TRADE:
            raise ValueError("invalid promoted family limit")
        return min(family_limit, self.probation_trade if probation else self.promoted_trade)


STANDARD_PROFILE = RiskProfile()
SMALL_PROFILE = replace(STANDARD_PROFILE, structures=8, session_count=3, promoted_trade=D(".015"))


def risk_profile_from_config(config: object) -> RiskProfile:
    name = getattr(config, "OPTIONS_RISK_PROFILE", "standard")
    if name not in {"standard", "small"}:
        raise ValueError("unknown options risk profile")
    base = SMALL_PROFILE if name == "small" else STANDARD_PROFILE
    config_overrides = getattr(config, "options_desk_risk_overrides", None)
    return base.tightened(config_overrides()) if callable(config_overrides) else base


@dataclass(frozen=True)
class SessionClose:
    session: int
    pnl: Decimal


@dataclass(frozen=True)
class BrakeState:
    """Restart-safe state; session indexes must be contiguous exchange trading sessions.

    Persist updated state on every observation, before admitting an opening. The supplied
    P&L is incremental flow-neutral desk P&L in the current session (not account P&L).
    """

    closes: tuple[SessionClose, ...] = ()
    pause_through: int | None = None
    pause_session: int | None = None
    pause_rolling: Decimal | None = None
    release_recorded: bool = False
    session_latched: int | None = None
    last_observed: int | None = None
    last_rolling: Decimal | None = None

    def __post_init__(self) -> None:
        ids = [row.session for row in self.closes]
        if (len(ids) >= ROLLING_SESSIONS or ids != sorted(set(ids))
                or any(b != a + 1 for a, b in zip(ids, ids[1:], strict=False))
                or any(not row.pnl.is_finite() for row in self.closes)
                or (ids and (self.last_observed is None or ids[-1] > self.last_observed))
                or bool(self.pause_through is None) != bool(self.pause_session is None)
                or (self.pause_through is not None and self.pause_through - self.pause_session < PAUSE_SESSIONS)
                or bool(self.last_rolling is None) != bool(self.last_observed is None)
                or (self.pause_rolling is not None and
                    (not self.pause_rolling.is_finite() or self.pause_rolling >= ZERO or self.pause_session is None))
                or (self.release_recorded and (self.pause_through is None or self.last_observed is None
                                               or self.last_observed <= self.pause_through))
                or (self.last_rolling is not None and not self.last_rolling.is_finite())
                or any(x is not None and (self.last_observed is None or x > self.last_observed)
                       for x in (self.pause_session, self.session_latched))):
            raise ValueError("invalid desk brake history")

    def to_record(self) -> dict:
        return {
            "schema": 1,
            "closes": [[r.session, str(r.pnl)] for r in self.closes],
            "pause_through": self.pause_through,
            "pause_session": self.pause_session,
            "pause_rolling": None if self.pause_rolling is None else str(self.pause_rolling),
            "release_recorded": self.release_recorded,
            "session_latched": self.session_latched,
            "last_observed": self.last_observed,
            "last_rolling": None if self.last_rolling is None else str(self.last_rolling),
        }

    @classmethod
    def from_record(cls, record: Mapping) -> "BrakeState":
        """Raise on a corrupt record; a caller must block opens, not use a blank state."""
        try:
            integers = ("pause_through", "pause_session", "session_latched", "last_observed")
            money = ("pause_rolling", "last_rolling")
            if (set(record) != {"schema", "closes", "release_recorded", *integers, *money}
                    or type(record["schema"]) is not int or record["schema"] != 1
                    or type(record["release_recorded"]) is not bool
                    or any(record[k] is not None and (type(record[k]) is not int or record[k] < 0)
                           for k in integers)
                    or any(record[k] is not None and not isinstance(record[k], str) for k in money)
                    or not isinstance(record["closes"], list)):
                raise ValueError("invalid desk brake record")
            closes = []
            for row in record["closes"]:
                if (not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int or row[0] < 0
                        or not isinstance(row[1], str)):
                    raise ValueError("invalid desk brake close")
                closes.append(SessionClose(row[0], decimal(row[1])))
            return cls(
                closes=tuple(closes), release_recorded=record["release_recorded"],
                **{k: record[k] for k in integers},
                **{k: None if record[k] is None else decimal(record[k]) for k in money},
            )
        except (ArithmeticError, KeyError, TypeError) as exc:
            raise ValueError("invalid desk brake record") from exc


@dataclass(frozen=True)
class BrakeDecision:
    state: BrakeState
    reasons: tuple[str, ...] = ()
    probation_only: bool = False
    events: tuple[str, ...] = ()


def observe_brake(
    state: BrakeState, *, session: int, pnl: Decimal, equity: Decimal,
    profile: RiskProfile = STANDARD_PROFILE, closing: bool = False,
) -> BrakeDecision:
    if (type(session) is not int or session < 0 or not pnl.is_finite()
            or not equity.is_finite() or equity <= ZERO):
        raise ValueError("invalid desk brake observation")
    if (state.last_observed is not None and session not in {state.last_observed, state.last_observed + 1}
            or state.closes and session not in {state.closes[-1].session, state.closes[-1].session + 1}
            or (not state.closes and state.last_observed is not None and session > state.last_observed)):
        return BrakeDecision(state, ("desk_pnl_history_unavailable",))
    duplicate = bool(state.closes and state.closes[-1].session == session)
    if duplicate:
        if not closing or state.closes[-1].pnl != pnl:
            return BrakeDecision(state, ("desk_session_already_closed",))
    rolling = state.last_rolling if duplicate else pnl + sum((r.pnl for r in state.closes if r.session < session), ZERO)
    if rolling is None:  # protected by the persisted state invariant
        raise ValueError("desk rolling P&L missing")
    through, paused_at, anchor = state.pause_through, state.pause_session, state.pause_rolling
    latched, released = state.session_latched, state.release_recorded
    events = []
    if not duplicate and pnl <= -equity * profile.session_loss and latched != session:
        latched = session
        events.append("desk_session_loss_latched")
    if through is not None and session > through and not released:
        released = True
        events.append("desk_rolling_pause_released")
    if (not duplicate and rolling <= -equity * profile.rolling_pause
            and (through is None or session > through)
            and (anchor is None or pnl < ZERO and rolling < anchor
                 and (session != state.last_observed or rolling < state.last_rolling))):
        # Pause immediately, and for the next five full exchange sessions.
        through, paused_at, anchor, released = session + profile.pause_sessions, session, rolling, False
        events.append("desk_rolling_pause_latched")
    if not duplicate and rolling > -equity * profile.rolling_probation and (through is None or session > through):
        anchor = None
    reasons = []
    if latched == session:
        reasons.append("desk_session_loss")
    if through is not None and session <= through:
        reasons.append("desk_rolling_pause")
    closes = state.closes
    if closing and not duplicate:
        closes = (*closes, SessionClose(session, pnl))[-(ROLLING_SESSIONS - 1):]
    updated = BrakeState(closes, through, paused_at, anchor, released, latched, session, rolling)
    probation = rolling <= -equity * profile.rolling_probation or through is not None and session == through + 1
    return BrakeDecision(updated, tuple(reasons), probation, tuple(events))


@dataclass(frozen=True)
class Greeks:
    delta: Decimal
    gamma: Decimal
    vega: Decimal
    theta: Decimal

    def __post_init__(self) -> None:
        if not all(v.is_finite() for v in self.values()):
            raise ValueError("nonfinite option Greeks")

    def values(self) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        return self.delta, self.gamma, self.vega, self.theta

    @classmethod
    def position_leg(
        cls, *, spot: Decimal, contracts: int, multiplier: int,
        delta: Decimal, gamma: Decimal, vega_point: Decimal, theta_day: Decimal,
    ) -> "Greeks":
        if spot <= ZERO or multiplier <= 0 or contracts == 0:
            raise ValueError("invalid option Greek position")
        shares = contracts * multiplier
        return cls(shares * delta * spot, shares * gamma * (D(".05") * spot) ** 2 / 2,
                   shares * vega_point, shares * theta_day)

    @classmethod
    def combine(cls, greeks: Sequence["Greeks"]) -> "Greeks":
        return cls(*(sum((g.values()[i] for g in greeks), ZERO) for i in range(4)))


@dataclass(frozen=True)
class PackageRisk:
    structure_id: str
    issuer: str
    sector: str
    expirations: tuple[date, ...]
    max_loss: Decimal
    greeks: Greeks
    assignment: Decimal = ZERO
    earnings_spanning: bool = False
    earnings_eligible: bool = False
    stress_legs: tuple[StressLeg, ...] = ()
    earnings_loss: Decimal | None = None  # certified admission loss for a held R10 structure
    net_credit: bool | None = None
    directional_groups: tuple[str, ...] = ()
    certified_loss: Decimal | None = None

    @property
    def certified_open_loss(self) -> Decimal:
        return self.max_loss if self.certified_loss is None else max(self.max_loss, self.certified_loss)

    @property
    def verified_xsp(self) -> bool:
        return (bool(self.stress_legs) and len(self.expirations) == 1
                and all(leg.xsp_settlement_verified and leg.underlying == "XSP" and leg.expiry == self.expirations[0]
                        for leg in self.stress_legs))

    @property
    def short_premium(self) -> bool:
        # A short leg alone also occurs in a debit vertical. Package cash flow
        # is journaled separately; missing evidence conservatively counts it.
        return self.net_credit is not False and any(leg.shares < 0 for leg in self.stress_legs)

    def __post_init__(self) -> None:
        if (not self.structure_id or not self.issuer or not self.sector or not self.expirations
                or not self.max_loss.is_finite() or not self.assignment.is_finite()
                or min(self.max_loss, self.assignment) < ZERO
                or (self.certified_loss is not None
                    and (not self.certified_loss.is_finite() or self.certified_loss <= ZERO))
                or (self.earnings_loss is not None
                    and (not self.earnings_loss.is_finite() or self.earnings_loss < self.max_loss))):
            raise ValueError("invalid option package risk")


@dataclass(frozen=True)
class OptionOrderRisk:
    """Authoritative initial reserves and loss for the final admitted order."""

    max_loss: Decimal
    cash_reserved: Decimal
    options_bp_reserved: Decimal
    broker_bp_required: Decimal
    maintenance_reserved: Decimal
    assignment_notional: Decimal
    notes: tuple[str, ...] = ()

    def covers(self, other: "OptionOrderRisk") -> bool:
        limits = ("max_loss", "cash_reserved", "options_bp_reserved", "broker_bp_required",
                  "maintenance_reserved", "assignment_notional")
        return all(getattr(self, key) >= getattr(other, key) >= ZERO for key in limits)


def option_order_costs(
    economics: object, *, net: Decimal, lots: int, ratios: Sequence[int], fee: Decimal,
    assignment: Decimal = ZERO, notes: tuple[str, ...] = (),
) -> OptionOrderRisk:
    # PayoffResult is float-shaped but broker orders are cent quotes on standard
    # contracts. Normalize only binary residue before exact Decimal limits.
    loss, broker_bp, maint = (
        decimal(getattr(economics, k)).quantize(D(".000001")) * lots
        for k in ("max_loss", "bp_required", "maint_margin")
    )
    if min(loss, broker_bp, maint, fee, assignment) < ZERO or loss <= ZERO or not ratios or lots <= 0:
        raise ValueError("invalid option payoff costs")
    friction = max(fee, D(5 * lots * sum(ratios)))
    debit = max(ZERO, net)
    return OptionOrderRisk(loss + friction, debit + friction, max(broker_bp, maint, debit) + friction,
                           broker_bp, maint, assignment, notes)


@dataclass(frozen=True)
class DeskRiskContext:
    """A reconciled, point-in-time view built under the shared account capital lock.

    Portfolio contains each open/pending structure once. Session counters are gross
    spent plus reserved, excluding the candidate, and cannot be reset on closure.
    """

    as_of: date
    next_session: date
    portfolio: tuple[PackageRisk, ...]
    session_risk: Decimal
    session_count: int
    all_families_probation: bool
    brake: BrakeDecision
    profile: RiskProfile = STANDARD_PROFILE
    stock_betas: Mapping[str, Decimal] | None = None
    session_index: int | None = None
    tier_anchor: TierAnchor | None = None


def stress_legs_from(
    selection: "Selection", chain: "ChainView", *, lots: int = 1, issuer: str | None = None,
    dividends: tuple[Dividend, ...] | None = None, beta: Decimal = D(1), rate: Decimal = D(".04"),
    quote_delay_s: int = 0, assignment_maintenance_floor: Decimal = ZERO,
) -> tuple[StressLeg, ...]:
    """Link each exact selected leg to its own quote; do not trust aggregate IV/Greeks."""
    if type(lots) is not int or lots < 1:
        raise ValueError("invalid stress lot")
    result = []
    for leg in selection.legs:
        q = chain.quotes.get(leg.symbol)
        if q is None or q.bid is None or q.ask is None or q.quote_at is None:
            raise ValueError("option stress quote unavailable")
        if (q.symbol != leg.symbol or q.underlying != chain.underlying
                or q.expiry != leg.expiry or q.type != leg.type or decimal(q.strike) != decimal(leg.strike)):
            raise ValueError("option stress quote does not match selected leg")
        grade = str(getattr(q, "grade", "indicative"))
        result.append(with_risk_iv(StressLeg(
            leg.symbol, chain.underlying, issuer or chain.underlying, leg.expiry, leg.type,
            decimal(leg.strike), decimal(chain.spot), lots * leg.ratio * (1 if leg.side == "buy" else -1),
            decimal(q.bid), decimal(q.ask), None if q.iv is None else decimal(q.iv), dividends, beta, 100, rate,
            quote_at=q.quote_at, spot_at=chain.spot_at, quote_grade=grade,
            quote_delay_s=quote_delay_s if grade == "delayed" else 0,
            assignment_maintenance_floor=assignment_maintenance_floor,
            xsp_settlement_verified=getattr(q, "xsp_settlement_verified", False),
        ), chain.today))
    return tuple(result)


def greeks_from_stress_legs(stress_legs: Sequence[StressLeg], as_of: date) -> Greeks:
    if not stress_legs:
        raise ValueError("missing desk risk Greeks")
    values = []
    for leg in stress_legs:
        delta, gamma, vega, theta = leg_greeks(leg, as_of)
        values.append(Greeks.position_leg(
            spot=leg.spot, contracts=leg.contracts, multiplier=leg.multiplier,
            delta=delta, gamma=gamma, vega_point=vega, theta_day=theta,
        ))
    return Greeks.combine(values)


def greek_reasons(packages: Sequence[PackageRisk], equity: Decimal) -> tuple[str, ...]:
    reasons = []
    net = Greeks.combine([p.greeks for p in packages]).values()
    limits = (
        ("delta", "-.25", ".30", ".80"),
        ("gamma", "-.006", ".010", ".020"),
        ("vega", "-.0015", ".0025", ".0045"),
        ("theta", "-.0012", ".0015", ".0030"),
    )
    for i, (name, low, high, gross) in enumerate(limits):
        # Multiply through instead of rounding repeating 20/14 factors at thresholds.
        if not D(low) * equity * 20 <= net[i] * 14 <= D(high) * equity * 20:
            reasons.append(f"desk_net_{name}")
        absolute = sum((abs(p.greeks.values()[i]) for p in packages), ZERO)
        if absolute * 14 > D(gross) * equity * 20:
            reasons.append(f"desk_gross_{name}")
    by_issuer: dict[str, list[Greeks]] = defaultdict(list)
    for package in packages:
        by_issuer[package.issuer].append(package.greeks)
    for values in by_issuer.values():
        risk = Greeks.combine(values)
        if abs(risk.delta) * 14 > D(".12") * equity * 20:
            reasons.append("desk_issuer_delta")
        if risk.gamma * 14 < -D(".003") * equity * 20:
            reasons.append("desk_issuer_gamma")
    return tuple(dict.fromkeys(reasons))


def package_reasons(
    *, candidate: PackageRisk, portfolio: Sequence[PackageRisk], equity: Decimal,
    lots: int, family_limit: Decimal, probation: bool, all_families_probation: bool,
    session_risk: Decimal, session_count: int,
    profile: RiskProfile = STANDARD_PROFILE,
    tier: TierPolicy | None = None,
    as_of: date | None = None,
) -> tuple[str, ...]:
    if (not equity.is_finite() or equity <= ZERO or type(lots) is not int or lots < 1
            or type(session_count) is not int or session_count < 0
            or not session_risk.is_finite() or session_risk < ZERO):
        raise ValueError("invalid desk admission input")
    packages = (*portfolio, candidate)
    if len({p.structure_id for p in packages}) != len(packages):
        raise ValueError("duplicate desk package")
    reasons = []
    if probation and lots != 1:
        reasons.append("desk_probation_lots")
    per_trade = profile.trade_limit(probation=probation, family_limit=family_limit)
    if tier is not None:
        tier_limit = tier.xsp_trade if candidate.verified_xsp and candidate.short_premium else tier.other_trade
        per_trade = tier_limit if tier.tier is not IbkrTier.STANDARD else min(per_trade, tier_limit)
    if candidate.max_loss <= ZERO or candidate.max_loss > equity * per_trade:
        reasons.append("desk_trade_loss")
    total = profile.total_loss if tier is None or tier.tier is IbkrTier.STANDARD else tier.total
    slots = profile.structures if tier is None or tier.tier is IbkrTier.STANDARD else tier.slots
    new_risk = profile.session_risk if tier is None or tier.tier is IbkrTier.STANDARD else tier.new_risk
    excess_loss = sum(((p.max_loss if tier is None else p.certified_open_loss) for p in packages), ZERO)
    if excess_loss > equity * total:
        reasons.append("desk_total_loss")
    if len(packages) > slots:
        reasons.append("desk_structure_count")
    if session_risk + candidate.max_loss > equity * new_risk:
        reasons.append("desk_session_new_risk")
    limit = min(profile.session_count, profile.probation_session_count) if all_families_probation else profile.session_count
    if tier is not None and tier.tier is not IbkrTier.STANDARD:
        limit = tier.opens
    if session_count >= limit:
        reasons.append("desk_session_new_count")
    issuer: dict[str, Decimal] = defaultdict(Decimal)
    sector: dict[str, Decimal] = defaultdict(Decimal)
    expiry: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    earnings: dict[str, Decimal] = defaultdict(Decimal)
    assignment: dict[str, Decimal] = defaultdict(Decimal)
    for p in packages:
        if tier is None or not p.verified_xsp:
            charge = p.max_loss if tier is None else p.certified_open_loss
            issuer[p.issuer] += charge
            sector[p.sector] += charge
            for week in {(x.isocalendar().year, x.isocalendar().week) for x in p.expirations}:
                expiry[week] += charge
        if p.earnings_spanning:
            earnings[p.issuer] += p.max_loss if p.earnings_loss is None else p.earnings_loss
            if not p.earnings_eligible:
                reasons.append("desk_earnings_ineligible")
        assignment[p.issuer] += p.assignment
    for name, bucket, limit in (("issuer", issuer, profile.issuer), ("sector", sector, profile.sector),
                                ("expiry_week", expiry, profile.expiry_week), ("earnings_issuer", earnings,
                                                                              profile.earnings_issuer),
                                ("assignment_issuer", assignment, profile.assignment_issuer)):
        if max(bucket.values(), default=ZERO) > equity * limit:
            reasons.append(f"desk_{name}")
    if sum(earnings.values(), ZERO) > equity * profile.earnings_total:
        reasons.append("desk_earnings_total")
    gross_assignment = sum(assignment.values(), ZERO)
    if gross_assignment > equity * profile.assignment_total:
        reasons.append("desk_assignment_total")
    reasons.extend(greek_reasons(packages, equity))
    if tier is not None:
        if as_of is None:
            raise ValueError("missing I30 stress date")
        reasons.extend(tier_concentration(packages, equity, tier, as_of))
    return tuple(dict.fromkeys(reasons))


def tier_concentration(
    packages: Sequence[PackageRisk], equity: Decimal, tier: TierPolicy, as_of: date,
) -> tuple[str, ...]:
    """Gross authenticated risk, including working reservations. No cross-package IV credit."""
    reasons = []
    xsp = tuple(p for p in packages if p.verified_xsp)
    if sum((p.certified_open_loss for p in packages if p.short_premium), ZERO) > tier.short_premium * equity:
        reasons.append("ibkr_short_premium_concentration")
    if sum((p.certified_open_loss for p in xsp), ZERO) > tier.xsp_total * equity:
        reasons.append("ibkr_xsp_concentration")
    if len(xsp) > tier.xsp_slots:
        reasons.append("ibkr_xsp_slots")
    other = [p.issuer for p in packages if not p.verified_xsp]
    if len(set(other)) != len(other):
        reasons.append("ibkr_underlying_slots")
    weeks = defaultdict(Decimal)
    bias = defaultdict(int)
    for p in xsp:
        weeks[p.expirations[0].isocalendar()[:2]] += p.certified_open_loss
        if p.short_premium:
            for right in {leg.right for leg in p.stress_legs if leg.shares < 0}:
                bias[right] += 1
    if max(weeks.values(), default=ZERO) > tier.xsp_week * equity:
        reasons.append("ibkr_xsp_expiry_week")
    if max(bias.values(), default=0) > tier.same_bias:
        reasons.append("ibkr_xsp_same_bias")
    if abs(sum((p.greeks.delta for p in xsp), ZERO)) > tier.xsp_delta * equity:
        reasons.append("ibkr_xsp_delta")
    vol_loss = ZERO
    for p in xsp:
        pnl = ZERO
        for leg in p.stress_legs:
            iv = infer_iv(leg, as_of)
            pnl += (american_mark(leg, as_of, leg.spot, iv + D(".10"))
                    - american_mark(leg, as_of, leg.spot, iv)) * leg.shares
        vol_loss += max(ZERO, -pnl)
    if vol_loss > tier.xsp_vol_loss * equity:
        reasons.append("ibkr_xsp_vol_shock")
    def groups(p: PackageRisk) -> tuple[str, ...]:
        if p.issuer in {"XSP", "SPX", "SPY", "ES", "MES", "VOO", "IVV"}:
            return (*p.directional_groups, "SP500")
        return p.directional_groups or ((p.sector,) if p.sector not in {"Unknown", "Broad Index ETF"} else ())

    directional = defaultdict(Decimal)
    known_groups = {group for p in packages for group in groups(p)} or {"unclassified"}
    for p in packages:
        # These are adverse price directions, not return signs; they never net.
        signs = {"down" if p.greeks.delta > ZERO else "up"} if p.greeks.delta else {"up", "down"}
        if p.short_premium:
            signs |= {"down" if leg.right == "put" else "up" for leg in p.stress_legs if leg.shares < 0}
        for group in set(groups(p)) or known_groups:
            for sign in signs:
                directional[group, sign] += p.certified_open_loss
    if max(directional.values(), default=ZERO) > tier.directional_cluster * equity:
        reasons.append("ibkr_directional_cluster")
    return tuple(reasons)
