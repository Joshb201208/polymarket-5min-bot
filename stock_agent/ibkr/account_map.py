"""Normalize one coherent, source-stamped TWS USD account view.

Account tags and update behaviour:
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
"""

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol
from zoneinfo import ZoneInfo

from stock_agent.broker import Account
from stock_agent.ibkr.account_proof import MARGIN_NO_BORROW, regime_of
from stock_agent.margin_capacity import FxToUsd, MarginCapacity, MarginRegime, SettledCashSource


class AccountValue(Protocol):
    account: str
    tag: str
    value: str
    currency: str


def _number(raw: str | None) -> Decimal | None:
    try:
        value = Decimal(raw) if raw is not None else None
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value is not None and value.is_finite() and abs(value) < Decimal("1e100") else None


def _transition(raw: str | None) -> datetime | None:
    if raw in (None, "", "0"):
        return None
    try:
        if raw.isascii() and raw.isdecimal():
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        value = datetime.fromisoformat(raw)
        return value if value.utcoffset() is not None else None
    except (OverflowError, OSError, ValueError):
        return None


def _settlement_schedule(raw: str | None, at: datetime) -> Decimal | None:
    """Bound funds by proved current USD cash, reserving future debits but never credits."""
    if raw is None:
        return None
    today = at.astimezone(timezone.utc).date()
    schedule = []
    for row in raw.split(";"):
        day, separator, amount = row.partition(":")
        if not separator or len(day) != 8 or not day.isascii() or not day.isdecimal():
            return None
        try:
            date = datetime.strptime(day, "%Y%m%d").date()
        except ValueError:
            return None
        value = _number(amount)
        if value is None or (schedule and date <= schedule[-1][0]):
            return None
        schedule.append((date, value))
    # The date zone is undocumented. At the UTC/US securities calendar boundary,
    # don't treat tomorrow's settlement as available on account of UTC rollover.
    baseline, settled = schedule[0]
    if baseline != today or baseline != at.astimezone(ZoneInfo("America/New_York")).date():
        return None
    previous = settled
    for _, value in schedule[1:]:
        settled -= max(Decimal(0), previous - value)
        previous = value
    return settled


def map_account(
    values: Sequence[AccountValue], *, at: datetime,
    usd_ledger_cash: Decimal | None = None, unsettled_usd_debits: Decimal | None = None,
) -> Account:
    """Build account telemetry; ambiguous margin evidence never enables entries.

    `at` is the gateway's verified completed read time, never the time a
    caller happens to inspect a change-only cache.
    """
    accounts = {row.account for row in values}
    if len(accounts) != 1 or not next(iter(accounts), "") or at.utcoffset() is None:
        raise ValueError("account view missing identity or source time")
    fields: dict[tuple[str, str], str] = {}
    conflict = False
    for row in values:
        key = row.tag, row.currency
        if key in fields and fields[key] != row.value:
            conflict = True
        else:
            fields[key] = row.value

    def scalar(tag: str) -> str | None:
        candidates = {fields[(tag, c)] for c in ("", "USD") if (tag, c) in fields}
        return next(iter(candidates)) if len(candidates) == 1 else None

    def money(tag: str, *, tighter: str | None = None) -> Decimal | None:
        total = _number(fields.get((tag, "USD")))
        key = (f"{tag}-S", "USD")
        segment = _number(fields[key]) if key in fields else None
        if tighter is None or key not in fields:
            return total
        if total is None or segment is None:
            return None
        return min(total, segment) if tighter == "min" else max(total, segment)

    equity, cash = money("NetLiquidation"), money("TotalCashValue")
    if equity is None or cash is None:
        raise ValueError("missing USD account balances")
    # one regime reader (account_proof.regime_of): STKNOPT is exact, never a folded alias
    regime = {
        "cash": MarginRegime.CASH,
        "regt": MarginRegime.REG_T,
        "portfolio": MarginRegime.PORTFOLIO,
        MARGIN_NO_BORROW: MarginRegime.MARGIN_NO_BORROW,
    }.get(regime_of(scalar("TradingType-S") or ""))
    readiness = {v.strip().casefold() for (tag, _), v in fields.items() if tag == "AccountReady"}
    foreign_balances = [
        _number(raw) for (tag, currency), raw in fields.items()
        if tag in {"CashBalance", "TotalCashBalance", "TotalCashValue"}
        and currency not in {"", "BASE", "USD"}
    ]
    foreign_debt_or_unknown = any(v is None or v < 0 for v in foreign_balances)
    foreign_cash_present = any(v is not None and v > 0 for v in foreign_balances)
    settled = money("SettledCash", tighter="min")
    broker_settled_seen = any(tag in {"SettledCash", "SettledCash-S"} for tag, _ in fields)
    settled_source = SettledCashSource.BROKER_SETTLED_CASH if settled is not None else None
    usd_schedule_present = False
    if not broker_settled_seen:
        total_key, securities_key = ("SettledCashByDate", "USD"), ("SettledCashByDate-S", "USD")
        usd_schedule_present = total_key in fields or securities_key in fields
        settled = _settlement_schedule(fields.get(total_key), at)
        if securities_key in fields:
            securities = _settlement_schedule(fields[securities_key], at)
            settled = None if settled is None or securities is None else min(settled, securities)
        if settled is not None:
            settled_source = SettledCashSource.BROKER_SETTLEMENT_SCHEDULE
    usd_wallet = _number(fields.get(("CashBalance", "USD")))
    if ("CashBalance", "USD") not in fields and not foreign_cash_present:
        usd_wallet = (usd_ledger_cash if isinstance(usd_ledger_cash, Decimal) and usd_ledger_cash.is_finite()
                      else None)
    if foreign_cash_present:
        # Neither a base-currency converted balance nor foreign cash may
        # collateralize an implicit USD loan. Require actual USD cash evidence.
        settled = None if usd_wallet is None or settled is None else min(usd_wallet, settled)
    count = _number(scalar("DayTradesRemaining"))
    securities_excess = _number(fields.get(("ExcessLiquidity-S", "USD")))
    # ExchangeRate is a currency's rate to the account base, not to USD by
    # definition. Require explicit USD base, or a USD-only aggregate NLV
    # corroborated by a unity USD rate. Never interpret a BASE row as a currency.
    stated_base = {raw for (tag, _), raw in fields.items() if tag == "BaseCurrency"}
    nlv_currencies = {currency for tag, currency in fields if tag == "NetLiquidation"}
    usd_rate = fields.get(("ExchangeRate", "USD"))
    base_proved = stated_base == {"USD"} or (
        not stated_base and nlv_currencies <= {"USD", "BASE"} and _number(usd_rate) == 1
    )
    fx_rates = ()
    if (not conflict and readiness <= {"true", "1"} and base_proved
            and (usd_rate is None or _number(usd_rate) == 1)):
        fx_rates = tuple(sorted(
            (currency, FxToUsd(rate, at))
            for (tag, currency), raw in fields.items()
            if tag == "ExchangeRate" and currency != "USD"
            and len(currency) == 3 and currency.isascii() and currency.isalpha() and currency.isupper()
            and (rate := _number(raw)) is not None and rate > 0
        ))
    transition = scalar("LookAheadNextChange")
    ahead_tags = {"LookAheadInitMarginReq", "LookAheadMaintMarginReq",
                  "LookAheadAvailableFunds", "LookAheadExcessLiquidity"}
    no_pending_change = transition in {"0", ""} and bool(readiness) and all(
        _number(raw) is not None for (tag, currency), raw in fields.items()
        if currency == "USD" and tag.removesuffix("-S") in ahead_tags
    )
    capacity = MarginCapacity(
        at=at, currency="USD", regime=regime, equity=equity, buying_power=money("BuyingPower"),
        settled_cash=settled, equity_with_loan=money("EquityWithLoanValue"),
        initial_margin=money("InitMarginReq", tighter="max"), maintenance_margin=money("MaintMarginReq", tighter="max"),
        available=money("AvailableFunds", tighter="min"), excess=money("ExcessLiquidity"),
        full_initial_margin=money("FullInitMarginReq", tighter="max"),
        full_maintenance_margin=money("FullMaintMarginReq", tighter="max"),
        full_available=money("FullAvailableFunds", tighter="min"),
        full_excess=money("FullExcessLiquidity", tighter="min"),
        lookahead_initial_margin=money("LookAheadInitMarginReq", tighter="max"),
        lookahead_maintenance_margin=money("LookAheadMaintMarginReq", tighter="max"),
        lookahead_available=money("LookAheadAvailableFunds", tighter="min"),
        lookahead_excess=money("LookAheadExcessLiquidity", tighter="min"),
        lookahead_next_change=_transition(transition),
        sma=money("SMA", tighter="min"), cushion=_number(scalar("Cushion")),
        securities_excess=securities_excess,
        day_trades_remaining=int(count) if count is not None and count == count.to_integral_value() else None,
        foreign_cash_present=foreign_cash_present,
        # No proven complete all-currency source exists yet: never "none" from here.
        currency_state="some" if foreign_balances else "unknown",
        ready=(not conflict and not foreign_debt_or_unknown and readiness <= {"true", "1"}
               and scalar("BaseCurrency") in {None, "USD"}
               and (("ExcessLiquidity-S", "USD") not in fields or securities_excess is not None)),
        fx_rates=fx_rates,
        usd_ledger_cash=None if broker_settled_seen or (usd_schedule_present and settled is None) else usd_wallet,
        settled_cash_source=settled_source if settled is not None else None,
        no_pending_margin_change=no_pending_change,
        total_cash=cash, gross_position_value=money("GrossPositionValue"),
    ).with_unsettled_usd_debits(unsettled_usd_debits)
    # Keep raw broker equity/cash even when the detailed capacity is incomplete.
    # No fake Alpaca multiplier, overnight BP, or options-specific buying power.
    return Account(
        id=next(iter(accounts)), equity=equity, cash=cash, status="active",
        buying_power=capacity.buying_power or 0, initial_margin=capacity.initial_margin,
        maintenance_margin=capacity.maintenance_margin, sma=capacity.sma, margin_capacity=capacity,
    )
