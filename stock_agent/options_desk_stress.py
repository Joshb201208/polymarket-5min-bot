"""Scenario repricing inputs are independent of strategy selection and broker I/O."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from math import exp, isfinite, sqrt

D = Decimal
ZERO = D(0)
IV_FLOOR = D(".01")
INDEX_SHOCK = D("-.07")
_IV_SHOCK = D(".10")
_NAME_SHOCKS = (D("-.20"), D("-.10"), D(".10"), D(".20"))


@dataclass(frozen=True)
class Dividend:
    ex_date: date
    amount: Decimal

    def __post_init__(self) -> None:
        if not self.amount.is_finite() or self.amount <= ZERO:
            raise ValueError("invalid announced cash dividend")


@dataclass(frozen=True)
class StressLeg:
    contract: str
    underlying: str
    issuer: str
    expiry: date
    right: str
    strike: Decimal
    spot: Decimal
    contracts: int
    bid: Decimal
    ask: Decimal
    iv: Decimal | None
    dividends: tuple[Dividend, ...] | None = None
    beta: Decimal = D(1)
    multiplier: int = 100
    rate: Decimal = D(".04")
    quote_at: datetime | None = None
    spot_at: datetime | None = None
    quote_grade: str | None = None
    quote_delay_s: int = 0
    assignment_maintenance_floor: Decimal = ZERO
    xsp_settlement_verified: bool = False

    def __post_init__(self) -> None:
        numbers = (self.strike, self.spot, self.bid, self.ask, self.beta, self.rate, self.assignment_maintenance_floor)
        if (not self.contract or not self.underlying or not self.issuer or self.right not in {"call", "put"}
                or any(not x.is_finite() for x in numbers) or min(self.strike, self.spot) <= ZERO
                or not ZERO <= self.bid <= self.ask or self.ask <= ZERO
                or type(self.contracts) is not int or self.contracts == 0 or self.multiplier != 100
                or type(self.quote_delay_s) is not int or self.quote_delay_s not in {0, 900}
                or not ZERO <= self.assignment_maintenance_floor <= 1
                or (self.quote_delay_s != 0 and self.quote_grade != "delayed")
                or (self.quote_grade is not None and self.quote_grade not in {"realtime", "delayed", "indicative"})
                or (self.iv is not None and (not self.iv.is_finite() or not ZERO < self.iv <= 5))):
            raise ValueError("invalid or unsupported stress option leg")
        if type(self.xsp_settlement_verified) is not bool or self.xsp_settlement_verified and self.underlying != "XSP":
            raise ValueError("invalid XSP settlement evidence")

    def fresh(self, now: datetime, *, max_age: int = 120) -> bool:
        if (now.tzinfo is None or self.quote_at is None or self.spot_at is None
                or self.quote_at.tzinfo is None or self.spot_at.tzinfo is None or self.quote_grade is None):
            return False
        quote_age = (now - self.quote_at).total_seconds() - self.quote_delay_s
        return 0 <= quote_age <= max_age and 0 <= (now - self.spot_at).total_seconds() <= max_age

    @property
    def shares(self) -> int:
        return self.contracts * self.multiplier

    @property
    def midpoint(self) -> Decimal:
        return (self.bid + self.ask) / 2

    def intrinsic(self, spot: Decimal) -> Decimal:
        return max(ZERO, spot - self.strike if self.right == "call" else self.strike - spot)


@dataclass(frozen=True)
class StressStock:
    issuer: str
    shares: Decimal
    spot: Decimal
    beta: Decimal = D(1)

    def __post_init__(self) -> None:
        if (not self.issuer or any(not x.is_finite() for x in (self.shares, self.spot, self.beta))
                or self.spot <= ZERO):
            raise ValueError("invalid stock stress inputs")


@lru_cache(maxsize=8192)
def american_mark(leg: StressLeg, at: date, spot: Decimal, iv: Decimal) -> Decimal:
    """Escrowed-cash-dividend CRR lattice; early exercise at every node."""
    days = (leg.expiry - at).days
    if days <= 0:
        return leg.intrinsic(spot)
    if not spot.is_finite() or spot <= ZERO or not iv.is_finite() or iv <= ZERO:
        raise ValueError("invalid option stress spot or IV")
    rate = float(leg.rate)
    years, steps = days / 365, 48
    dt = years / steps
    up = exp(float(iv) * sqrt(dt))
    down = 1 / up
    p = (exp(rate * dt) - down) / (up - down)
    # A near-zero volatility at a longer expiry can break the CRR probability.
    # Increase dispersion minimally so expected growth stays inside the lattice.
    if not 0 < p < 1:
        up = exp(max(float(iv) * sqrt(dt), abs(rate) * dt + 1e-8))
        down = 1 / up
        p = (exp(rate * dt) - down) / (up - down)
    discount = exp(-rate * dt)
    cash = tuple(((d.ex_date - at).days / 365, float(d.amount))
                 for d in (leg.dividends or ()) if at < d.ex_date <= leg.expiry)
    escrow = [sum(amount * exp(-rate * (ex - step * dt)) for ex, amount in cash if ex > step * dt)
              for step in range(steps + 1)]
    underlying = float(spot) - escrow[0]
    if underlying <= 0:
        raise ValueError("cash dividend exceeds stressed underlying")
    strike, sign = float(leg.strike), 1 if leg.right == "call" else -1
    up_squared = up * up
    left = underlying * down ** steps
    stock = left + escrow[-1]
    values = []
    for _ in range(steps + 1):
        values.append(max(0.0, sign * (stock - strike)))
        stock = (stock - escrow[-1]) * up_squared + escrow[-1]
    for step in range(steps - 1, -1, -1):
        left *= up
        stock = left + escrow[step]
        for col in range(step + 1):
            exercise = max(0.0, sign * (stock - strike))
            continuation = discount * ((1 - p) * values[col] + p * values[col + 1])
            values[col] = continuation if leg.xsp_settlement_verified else max(exercise, continuation)
            stock = (stock - escrow[step]) * up_squared + escrow[step]
    if not isfinite(values[0]):
        raise ValueError("nonfinite stress repricing")
    return D(str(values[0]))


@lru_cache(maxsize=2048)
def infer_iv(leg: StressLeg, at: date) -> Decimal:
    """Risk-only IV; never used for strike selection or to label a quote realtime."""
    if leg.iv is not None:
        return max(IV_FLOOR, leg.iv)
    low, high = IV_FLOOR, D(5)
    price = leg.midpoint
    if (at >= leg.expiry or price <= leg.intrinsic(leg.spot) or
            not american_mark(leg, at, leg.spot, low) <= price <= american_mark(leg, at, leg.spot, high)):
        raise ValueError("cannot infer stress IV from available quote")
    for _ in range(24):
        mid = (low + high) / 2
        if american_mark(leg, at, leg.spot, mid) < price:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def with_risk_iv(leg: StressLeg, at: date) -> StressLeg:
    return replace(leg, iv=infer_iv(leg, at))


def leg_greeks(leg: StressLeg, at: date) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    iv = infer_iv(leg, at)
    if at >= leg.expiry:
        raise ValueError("expired option has no entry Greeks")
    spot = leg.spot
    # Smooth lattice kinks over a small, symmetric spot change rather than differentiating
    # two nearly identical nodes. The gamma measure is still Taylor P&L at a 5% shock.
    move = spot * D(".02")
    mid = american_mark(leg, at, spot, iv)
    hi = american_mark(leg, at, spot + move, iv)
    lo = american_mark(leg, at, spot - move, iv)
    low_iv = max(IV_FLOOR, iv - D(".01"))
    high_iv = iv + D(".01")
    vega = ((american_mark(leg, at, spot, high_iv) - american_mark(leg, at, spot, low_iv))
            * D(".01") / (high_iv - low_iv))
    return ((hi - lo) / (2 * move), max(ZERO, (hi - 2 * mid + lo) / move ** 2), vega,
            american_mark(leg, at + timedelta(days=1), spot, iv) - mid)


@dataclass(frozen=True)
class StressScenario:
    kind: str
    issuer: str | None
    price_move: Decimal
    iv_move: Decimal
    at: date

    def spot_factor(self, issuer: str, beta: Decimal) -> Decimal:
        if self.kind == "index":
            return 1 + self.price_move * min(D(2), max(D(".75"), beta))
        return 1 + self.price_move if self.issuer is not None and issuer == self.issuer else D(1)

    @property
    def desk_cap(self) -> Decimal:
        if self.kind == "index":
            return D(".03")
        if self.kind == "iv":
            return D(".025")
        return D(".01") if abs(self.price_move) == D(".10") else D(".02")

    @property
    def account_cap(self) -> Decimal | None:
        if self.kind == "index":
            return D(".12")
        return D(".03") if abs(self.price_move) == D(".20") else None


def stress_grid(
    issuers: set[str], at: date, next_session: date, *, two_sided_index: bool = False,
) -> tuple[StressScenario, ...]:
    if next_session <= at:
        raise ValueError("risk needs the next exchange session date")
    return tuple(
        scenario
        for when in (at, next_session)
        for scenario in (
            *(StressScenario("iv", None, ZERO, iv, when) for iv in (-_IV_SHOCK, _IV_SHOCK)),
            *(StressScenario("index", None, price, iv, when)
              for price in (INDEX_SHOCK, -INDEX_SHOCK)[:2 if two_sided_index else 1]
              for iv in (ZERO, -_IV_SHOCK, _IV_SHOCK)),
            *(StressScenario("name", issuer, jump, iv, when) for issuer in sorted(issuers)
              for jump in _NAME_SHOCKS for iv in (ZERO, -_IV_SHOCK, _IV_SHOCK)),
        )
    )


def _leg_stress(
    leg: StressLeg, scenario: StressScenario, as_of: date,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return conservative P&L, unpaired delivery maintenance, and shocked spot."""
    sp = leg.spot * scenario.spot_factor(leg.issuer, leg.beta)
    carried_dividend = sum((d.amount for d in (leg.dividends or ()) if as_of < d.ex_date <= scenario.at), ZERO)
    sp = max(D(".01"), sp - carried_dividend)
    intrinsic = leg.intrinsic(sp)
    assigned_margin = ZERO
    if scenario.at >= leg.expiry:
        future = intrinsic
    else:
        iv = infer_iv(leg, as_of)
        base = american_mark(leg, as_of, leg.spot, iv)
        marked = american_mark(leg, scenario.at, sp, max(IV_FLOOR, iv + scenario.iv_move))
        future = max(intrinsic, leg.midpoint + marked - base)
        spread = (leg.ask - leg.bid) / 2
        future = max(intrinsic, future - spread) if leg.shares > 0 else future + spread
    pnl = (future - leg.midpoint) * leg.shares
    if leg.shares < 0 and not leg.xsp_settlement_verified:
        # Gross delivery is tested independently of any contingent long exercise. When
        # ITM, short-option P&L is also bounded by immediate stock delivery + remediation.
        if intrinsic > ZERO:
            stock_delivery = (intrinsic - leg.midpoint) * leg.shares
            pnl = min(pnl, stock_delivery - abs(leg.shares) * sp * D(".0025"))
            assigned_margin = abs(leg.shares) * _stock_delivery_margin_per_share(leg, sp)
    return pnl, assigned_margin, sp


def _stock_delivery_margin_per_share(leg: StressLeg, spot: Decimal) -> Decimal:
    """Alpaca overnight house schedule, not gross settlement cash or initial margin.

    https://docs.alpaca.markets/us/docs/margin-and-short-selling
    A higher known asset requirement may tighten, never reduce, this baseline.
    """
    if leg.right == "put":  # short put assignment delivers long stock
        rate = D(1) if spot < D("2.50") else D(".50") if spot <= D(6) else D(".30")
        house = spot * rate
    else:  # short call assignment creates short stock
        house = max(D("2.50"), spot) if spot < D(5) else max(D(5), spot * D(".30"))
    return max(house, spot * leg.assignment_maintenance_floor)


def _package_stress(
    legs: tuple[StressLeg, ...], scenario: StressScenario, as_of: date,
) -> tuple[Decimal, Decimal]:
    shocks = [_leg_stress(leg, scenario, as_of) for leg in legs]
    pnl = sum((item[0] for item in shocks), ZERO)
    delivery = sum((item[1] for item in shocks), ZERO)
    if len(legs) == 2 and delivery > ZERO:
        buy_idx = next((i for i, leg in enumerate(legs) if leg.contracts > 0), None)
        if buy_idx is not None:
            buy, sell = legs[buy_idx], legs[1 - buy_idx]
            _, _, spot = shocks[1 - buy_idx]
            if (sell.contracts < 0 and buy.shares == -sell.shares and buy.right == sell.right
                    and buy.underlying == sell.underlying and buy.expiry == sell.expiry
                    and spot == shocks[buy_idx][2]
                    and buy.intrinsic(spot) > sell.intrinsic(spot) > ZERO):
                # Matched debit-vertical expiration delivers offsetting shares
                # only when both legs finish safely ITM. Before expiration or
                # near pin, test the one-sided early-assignment branch at house
                # maintenance; never assume the broker exercises our long early.
                if scenario.at >= sell.expiry and sell.intrinsic(spot) > max(D(".05"), spot * D(".005")):
                    delivery = ZERO
    return pnl, delivery


def hedge_reduces_stress(
    *, existing_packages: tuple[tuple[StressLeg, ...], ...], candidate: tuple[StressLeg, ...],
    stocks: tuple[StressStock, ...], as_of: date, issuer: str | None, friction: Decimal,
) -> bool:
    """Independently prove a >=10% downside-loss reduction for the hedge mandate."""
    scenario = StressScenario("index" if issuer is None else "name", issuer,
                              INDEX_SHOCK if issuer is None else D("-.10"), ZERO, as_of)
    stock_pnl = sum((s.shares * s.spot * (scenario.spot_factor(s.issuer, s.beta) - 1) for s in stocks), ZERO)
    before = stock_pnl + sum((_package_stress(p, scenario, as_of)[0] for p in existing_packages), ZERO)
    improvement = _package_stress(candidate, scenario, as_of)[0] - friction
    return before < ZERO and improvement >= -before * D(".10")


def stress_reasons(
    *, existing: tuple[StressLeg, ...], candidate: tuple[StressLeg, ...], stocks: tuple[StressStock, ...],
    equity: Decimal, maintenance: Decimal, as_of: date, next_session: date, friction: Decimal,
    report_existing: bool = False, baseline_maintenance: Decimal | None = None,
    existing_packages: tuple[tuple[StressLeg, ...], ...] | None = None,
    two_sided_index: bool = False, verified_reducing_hedge: bool = False,
) -> tuple[str, ...]:
    if not all(x.is_finite() for x in (equity, maintenance, friction)) or min(equity, maintenance, friction) < ZERO:
        raise ValueError("invalid account stress inputs")
    all_legs = (*existing, *candidate)
    if (not candidate and not report_existing) or equity <= ZERO:
        raise ValueError("option order missing its stress legs")
    issuers = {s.issuer for s in stocks} | {leg.issuer for leg in all_legs}
    packages = existing_packages if existing_packages is not None else tuple((leg,) for leg in existing)
    if existing_packages is not None and tuple(leg for row in existing_packages for leg in row) != existing:
        raise ValueError("existing stress package legs do not match the book")
    reasons: set[str] = set()
    for scenario in stress_grid(issuers, as_of, next_session, two_sided_index=two_sided_index):
        # Positions with the same security are deliberately not netted across packages.
        existing_shocks = [_package_stress(row, scenario, as_of) for row in packages]
        candidate_pnl, candidate_delivery = _package_stress(candidate, scenario, as_of)
        existing_pnl = sum((i[0] for i in existing_shocks), ZERO)
        new_pnl = candidate_pnl - friction
        options_pnl = existing_pnl + new_pnl
        stock_pnl = sum((s.shares * s.spot * (scenario.spot_factor(s.issuer, s.beta) - 1) for s in stocks), ZERO)
        if (-options_pnl * 14 > scenario.desk_cap * equity * 20
                and (not verified_reducing_hedge or new_pnl <= ZERO)):
            reasons.add(f"desk_stress_{scenario.kind}")
        account_loss = -(options_pnl + stock_pnl)
        if (scenario.account_cap is not None and account_loss > equity * scenario.account_cap
                and (report_existing or account_loss >= -(existing_pnl + stock_pnl))):
            reasons.add(f"account_stress_{scenario.kind}")
        equity_after = equity - account_loss
        delivery_maintenance = sum((i[1] for i in existing_shocks), candidate_delivery)
        if equity_after <= ZERO:
            reasons.add("account_stress_maintenance")
        else:
            excess = (equity_after - maintenance - delivery_maintenance) / equity_after
            if excess < D(".15"):
                # A hedge can improve a pre-existing scenario breach, but a new
                # package can never create a breach or worsen one. The actual
                # account's 25% floor is enforced separately before any stress.
                before_equity = equity + stock_pnl + existing_pnl
                if report_existing or baseline_maintenance is None:
                    reasons.add("account_stress_maintenance")
                elif before_equity <= ZERO:
                    # A solvent projected account is an improvement.
                    continue
                else:
                    before_delivery = sum((i[1] for i in existing_shocks), ZERO)
                    before_excess = (before_equity - baseline_maintenance - before_delivery) / before_equity
                    if before_excess >= D(".15") or excess <= before_excess:
                        reasons.add("account_stress_maintenance")
    return tuple(sorted(reasons))
