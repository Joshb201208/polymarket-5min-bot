"""Broker-neutral capital evidence. All money is in the account's proved currency."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

ZERO = Decimal(0)
ENTRY_BUFFER = Decimal(".25")
TRIM_BUFFER = Decimal(".15")
PORTFOLIO_MARGIN_MIN = Decimal(100_000)
BORROWING_MIN_EQUITY = Decimal(2_000)
ACCOUNT_MAX_AGE = timedelta(seconds=210)
# F1(a) with borrowing off: gross positions may not exceed this share of NetLiq.
CASH_FUNDED_GROSS = Decimal(".98")
PDT_EQUITY = Decimal(25_000)
PDT_MAX_DAY_TRADES = 3


class MarginRegime(StrEnum):
    CASH = "cash"
    REG_T = "reg_t"
    PORTFOLIO = "portfolio"
    # Lead 29 Dec 2026: the live account's exact TradingType-S STKNOPT. A margin account
    # that never borrows (MARGIN_ENABLED false, so the cash_funded path); PDT applies (not CASH).
    MARGIN_NO_BORROW = "margin_no_borrow"


class SettledCashSource(StrEnum):
    BROKER_SETTLED_CASH = "broker_settled_cash"
    BROKER_SETTLEMENT_SCHEDULE = "broker_settlement_schedule"
    DERIVED_USD_LEDGER = "derived_usd_ledger"


@dataclass(frozen=True)
class FxToUsd:
    """Account-stream translation rate, not a fill-time FX quote or conversion."""

    usd_per_unit: Decimal
    at: datetime


@dataclass(frozen=True)
class MarginCapacity:
    at: datetime
    currency: str
    regime: MarginRegime | None
    equity: Decimal
    buying_power: Decimal | None = None
    settled_cash: Decimal | None = None
    equity_with_loan: Decimal | None = None
    initial_margin: Decimal | None = None
    maintenance_margin: Decimal | None = None
    available: Decimal | None = None
    excess: Decimal | None = None
    full_initial_margin: Decimal | None = None
    full_maintenance_margin: Decimal | None = None
    full_available: Decimal | None = None
    full_excess: Decimal | None = None
    lookahead_initial_margin: Decimal | None = None
    lookahead_maintenance_margin: Decimal | None = None
    lookahead_available: Decimal | None = None
    lookahead_excess: Decimal | None = None
    lookahead_next_change: datetime | None = None
    sma: Decimal | None = None
    cushion: Decimal | None = None
    securities_excess: Decimal | None = None
    day_trades_remaining: int | None = None
    foreign_cash_present: bool = False
    # Foreign currency state: "none" only from an IBKR-proven, account-scoped, complete
    # all-currency ledger; "some" when pinned rows show foreign cash/debt; else "unknown".
    # Entries need "none" (risk ruling 3 Dec 2026). Unknown is never read as zero.
    currency_state: str = "unknown"
    ready: bool = False
    fx_rates: tuple[tuple[str, FxToUsd], ...] = ()
    usd_ledger_cash: Decimal | None = None
    settled_cash_source: SettledCashSource | None = None
    no_pending_margin_change: bool = False
    # F1 inputs when the broker sends no SettledCash (IBSG): this read's USD TotalCashValue
    # and GrossPositionValue. None is unknown, never zero.
    total_cash: Decimal | None = None
    gross_position_value: Decimal | None = None
    # F5: our own day trades in the rolling window from the executions journal, and the
    # symbols sold today. own_day_trades None: journal not durable; sold_today None: the
    # journal is unreadable (every buy-back is then treated as a possible round trip).
    own_day_trades: int | None = None
    sold_today: frozenset[str] | None = frozenset()

    @property
    def fx_to_usd(self) -> dict[str, FxToUsd]:
        return dict(self.fx_rates)

    def with_unsettled_usd_debits(self, debits: Decimal | None) -> "MarginCapacity":
        """Apply a verified journal reserve to the same account's USD wallet; None is unknown."""
        if (self.currency != "USD" or not isinstance(debits, Decimal) or not debits.is_finite() or debits < ZERO
                or not isinstance(self.usd_ledger_cash, Decimal) or not self.usd_ledger_cash.is_finite()
                or self.settled_cash_source is SettledCashSource.BROKER_SETTLED_CASH):
            return self
        derived = self.usd_ledger_cash - debits
        if self.settled_cash is not None and self.settled_cash < derived:
            return self
        return replace(self, settled_cash=derived, settled_cash_source=SettledCashSource.DERIVED_USD_LEDGER)

    def project(self, now: datetime, *, borrowing: bool, flat: bool = False) -> "MarginProjection | None":
        if (not self.ready or self.currency != "USD" or self.regime is None
                or now.utcoffset() is None or self.at.utcoffset() is None
                or not timedelta() <= now - self.at <= ACCOUNT_MAX_AGE):
            return None
        no_transition = self.no_pending_margin_change and flat is True
        regular = (self.lookahead_next_change is not None and self.lookahead_next_change.utcoffset() is not None
                   and self.lookahead_next_change > now)
        lookahead = (self.lookahead_initial_margin, self.lookahead_maintenance_margin, self.lookahead_available,
                     self.lookahead_excess)
        if no_transition:
            current = (self.initial_margin, self.maintenance_margin, self.available, self.excess)
            if (self.lookahead_next_change is not None
                    or (self.initial_margin, self.maintenance_margin, self.full_initial_margin,
                        self.full_maintenance_margin) != (ZERO,) * 4
                    or any(v is not None and v != c for v, c in zip(lookahead, current, strict=True))):
                return None
            lookahead = current
        elif not regular:
            return None
        ahead_initial, ahead_maintenance, ahead_available, ahead_excess = lookahead
        required = (
            self.equity, self.buying_power, self.equity_with_loan, self.initial_margin, self.maintenance_margin,
            self.available, self.excess, self.full_initial_margin, self.full_maintenance_margin, self.full_available,
            self.full_excess, ahead_initial, ahead_maintenance, ahead_available, ahead_excess, self.cushion,
        )
        if (any(not isinstance(value, Decimal) or not value.is_finite() for value in required)
                or self.equity <= ZERO
                or any(v < ZERO for v in (self.initial_margin, self.maintenance_margin, self.full_initial_margin,
                                           self.full_maintenance_margin, ahead_initial, ahead_maintenance))
                or abs(self.cushion - self.excess / self.equity) > Decimal(".005")):
            return None
        cash_funded = (not borrowing or self.regime == MarginRegime.CASH or self.foreign_cash_present
                       or self.equity < BORROWING_MIN_EQUITY)
        initial = min(self.available, self.full_available, ahead_available)
        if cash_funded:
            # Lead ruling F1 (3 Dec 2026): with borrowing off the limit is this read's USD
            # TotalCashValue and 0.98 x NetLiq - GrossPositionValue (IBSG sends no SettledCash;
            # the adapter's final-send permit applies the full F1 min with commitments, holds
            # and the 2% NetLiq buffer). The broker's own SettledCash, when sent, is one more
            # min. A schedule or ledger-derived figure is never a limit here. Residual
            # (ASSUMPTIONS F1): a pending FX/other credit not yet value-dated can leave a
            # temporary USD debit until it settles; the cost is interest.
            values = (self.total_cash, self.gross_position_value)
            if any(not isinstance(v, Decimal) or not v.is_finite() for v in values):
                return None
            initial = min(initial, self.total_cash, CASH_FUNDED_GROSS * self.equity - self.gross_position_value)
            if self.settled_cash_source is SettledCashSource.BROKER_SETTLED_CASH:
                if not isinstance(self.settled_cash, Decimal) or not self.settled_cash.is_finite():
                    return None
                initial = min(initial, self.settled_cash)
        # F5: SMA absent is not required (AvailableFunds governs); a delivered SMA is a limit.
        if self.sma is not None and (not isinstance(self.sma, Decimal) or not self.sma.is_finite()):
            return None
        excess = min(self.excess, self.full_excess, ahead_excess)
        if self.securities_excess is not None:
            if not isinstance(self.securities_excess, Decimal) or not self.securities_excess.is_finite():
                return None
            excess = min(excess, self.securities_excess)
        return MarginProjection(
            self.regime, max(ZERO, initial), max(ZERO, min(initial, self.buying_power)),
            excess, self.sma, self.day_trades_remaining, self.foreign_cash_present,
            self.equity, self.own_day_trades,
        )


@dataclass(frozen=True)
class MarginProjection:
    regime: MarginRegime
    option_funds: Decimal
    stock_funds: Decimal
    excess: Decimal
    sma: Decimal | None
    day_trades_remaining: int | None = None
    foreign_cash_present: bool = False
    equity: Decimal | None = None
    own_day_trades: int | None = None

    def reserve(self, *, funding: Decimal, maintenance: Decimal, equity_drag: Decimal = ZERO) -> "MarginProjection":
        if any(not value.is_finite() or value < ZERO for value in (funding, maintenance, equity_drag)):
            raise ValueError("invalid capital reservation")
        return replace(
            self, option_funds=self.option_funds - funding, stock_funds=self.stock_funds - funding,
            excess=self.excess - maintenance - equity_drag,
            sma=None if self.sma is None else self.sma - funding,
        )

    def deficiency(self, equity: Decimal) -> bool:
        return (
            self.excess <= ZERO
            or self.regime == MarginRegime.REG_T and self.sma is not None and self.sma <= ZERO
            or self.regime == MarginRegime.PORTFOLIO and equity < PORTFOLIO_MARGIN_MIN
        )

    def day_trade_brake(self) -> bool:
        """Reserve the final round trip for a protective exit (F5). A broker count, when
        sent, limits (-1 is broker-unlimited). Below 25,000 our own journal count also
        limits to 3 per window, even when the broker says -1; an unknown own count does
        not pause entries (the re-entry check refuses a new same-day round trip instead)."""
        if self.regime is MarginRegime.CASH:
            return False
        count = self.day_trades_remaining
        if count is not None and (type(count) is not int or count < -1 or 0 <= count <= 1):
            return True
        if self.equity is None or self.equity >= PDT_EQUITY:
            return False
        own = self.own_day_trades
        return own is not None and (type(own) is not int or own >= PDT_MAX_DAY_TRADES - 1)
