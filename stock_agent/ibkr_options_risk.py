"""I30 policy: session-anchored risk ceilings, independent of broker margin."""

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from stock_agent.broker_factory import broker_name

D = Decimal


class IbkrTier(StrEnum):
    SMALL = "SMALL"
    MID = "MID"
    STANDARD = "STANDARD"


def enabled(config: object) -> bool:
    if broker_name(config) != "ibkr":
        return False
    if getattr(config, "IBKR_OPTIONS_RISK_PROFILE", "EQUITY_TIERED") != "EQUITY_TIERED":
        raise ValueError("invalid IBKR options risk profile")
    return True


@dataclass(frozen=True)
class TierAnchor:
    session: date
    source_at: datetime
    equity: Decimal
    tier: IbkrTier
    below: int = 0

    def __post_init__(self) -> None:
        if (self.source_at.utcoffset() is None or not self.equity.is_finite() or self.equity <= 0
                or not isinstance(self.tier, IbkrTier) or type(self.below) is not int or not 0 <= self.below < 5
                or self.tier is IbkrTier.SMALL and self.below
                or self.tier is IbkrTier.SMALL and self.equity >= 25_000
                or self.tier is IbkrTier.MID and self.equity >= 100_000):
            raise ValueError("invalid IBKR tier anchor")

    def to_record(self) -> dict:
        return {"schema": 1, "session": self.session.isoformat(), "source_at": self.source_at.isoformat(),
                "equity": str(self.equity), "tier": self.tier.value, "below": self.below}

    @classmethod
    def from_record(cls, record: dict) -> "TierAnchor":
        if (set(record) != {"schema", "session", "source_at", "equity", "tier", "below"}
                or type(record["schema"]) is not int or record["schema"] != 1
                or any(not isinstance(record[k], str) for k in ("session", "source_at", "equity", "tier"))):
            raise ValueError("invalid IBKR tier record")
        return cls(date.fromisoformat(record["session"]), datetime.fromisoformat(record["source_at"]),
                   D(record["equity"]), IbkrTier(record["tier"]), record["below"])

    def budget_equity(self, live_equity: Decimal) -> Decimal:
        return min(self.equity, live_equity)


def advance_tier(
    prior: TierAnchor | None, *, session: date, previous: date | None, source_at: datetime, equity: Decimal,
) -> TierAnchor:
    if prior is not None:
        if prior.session == session:
            return prior
        if prior.session > session or prior.source_at >= source_at:
            raise ValueError("IBKR tier observation out of order")
    floor = IbkrTier.STANDARD if equity >= 100_000 else IbkrTier.MID if equity >= 25_000 else IbkrTier.SMALL
    tier = prior.tier if prior is not None else floor
    if floor is IbkrTier.STANDARD or tier is IbkrTier.SMALL:
        tier, below = floor, 0
    else:
        threshold = 90_000 if tier is IbkrTier.STANDARD else 22_500
        below = (1 + (prior.below if prior.session == previous else 0)) if equity < threshold else 0
        if below == 5:
            tier, below = (IbkrTier.MID if tier is IbkrTier.STANDARD else IbkrTier.SMALL), 0
    return TierAnchor(session, source_at, equity, tier, below)


@dataclass(frozen=True)
class TierPolicy:
    tier: IbkrTier
    xsp_trade: Decimal
    other_trade: Decimal
    total: Decimal
    new_risk: Decimal
    slots: int
    opens: int
    daily_latch: Decimal
    rolling_probation: Decimal
    rolling_pause: Decimal
    friction_max: Decimal
    condor_friction_max: Decimal
    planned_stop: Decimal
    short_premium: Decimal
    xsp_total: Decimal
    xsp_week: Decimal
    xsp_slots: int
    same_bias: int
    xsp_delta: Decimal
    xsp_vol_loss: Decimal
    directional_cluster: Decimal

    def brake_profile(self, base):
        return replace(base, session_loss=self.daily_latch, rolling_probation=self.rolling_probation,
                       rolling_pause=self.rolling_pause)


TIER_FIELDS = (
    "MAX_XSP_LOSS_PCT", "MAX_OTHER_LOSS_PCT", "MAX_OPEN_LOSS_PCT", "MAX_NEW_SESSION_LOSS_PCT",
    "MAX_SLOTS", "MAX_OPENS_PER_SESSION", "SESSION_LOSS_LATCH_PCT", "ROLLING_PROBATION_PCT", "ROLLING_PAUSE_PCT",
)
SHARED_FIELDS = (
    "FRICTION_MAX_PCT", "XSP_CONDOR_FRICTION_MAX_PCT", "PLANNED_STOP_MAX_PCT",
    "SHORT_PREMIUM_MAX_OPEN_LOSS_PCT", "XSP_MAX_OPEN_LOSS_PCT", "XSP_MAX_EXPIRY_WEEK_LOSS_PCT",
    "XSP_MAX_STRUCTURES", "XSP_MAX_SAME_BIAS", "XSP_MAX_NET_DELTA_NOTIONAL_PCT", "XSP_MAX_VOL_SHOCK_LOSS_PCT",
    "CORRELATED_DIRECTIONAL_CLUSTER_MAX_OPEN_LOSS_PCT",
)


def _limits(config, prefix, fields, ceilings):
    for suffix, ceiling in zip(fields, ceilings, strict=True):
        key = f"IBKR_OPTIONS_{prefix}{suffix}"
        raw = getattr(config, key, ceiling)
        if isinstance(raw, bool):
            raise ValueError(f"invalid I30 limit: {key}")
        value = D(str(raw))
        if not value.is_finite() or not 0 < value <= ceiling:
            raise ValueError(f"invalid I30 limit: {key}")
        if type(ceiling) is int and value != value.to_integral_value():
            raise ValueError(f"invalid I30 integer limit: {key}")
        yield int(value) if type(ceiling) is int else value


def tier_policy(config: object, tier: IbkrTier) -> TierPolicy:
    shared = tuple(_limits(config, "", SHARED_FIELDS, (
        D(".22"), D(".25"), D(".0175"), D(".20"), D(".15"), D(".10"), 3, 2, D("1"), D(".05"), D(".12"),
    )))
    if tier is IbkrTier.STANDARD:
        values = (D(".015"), D(".015"), D(".20"), D(".04"), 20, 6, D(".02"), D(".04"), D(".07"))
    else:
        ceilings = (
            (D(".05"), D(".03"), D(".40"), D(".10"), 12, 4, D(".04"), D(".08"), D(".12"))
            if tier is IbkrTier.SMALL
            else (D(".03"), D(".02"), D(".30"), D(".06"), 10, 3, D(".03"), D(".06"), D(".10"))
        )
        values = tuple(_limits(config, f"{tier.value}_", TIER_FIELDS, ceilings))
    p = TierPolicy(tier, *values, *shared)
    if (not max(p.xsp_trade, p.other_trade) <= p.new_risk <= p.total
            or not p.daily_latch < p.rolling_probation < p.rolling_pause
            or p.opens > p.slots or p.same_bias > p.xsp_slots):
        raise ValueError("inconsistent I30 limits")
    short = min(p.short_premium, p.total)
    xsp = min(p.xsp_total, short)
    slots = min(p.xsp_slots, p.slots)
    return replace(p, short_premium=short, xsp_total=xsp, xsp_week=min(p.xsp_week, xsp),
                   xsp_slots=slots, same_bias=min(p.same_bias, slots),
                   directional_cluster=min(p.directional_cluster, p.total))
