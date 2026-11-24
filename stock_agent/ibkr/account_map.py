"""Normalize one coherent, source-stamped TWS USD account view.

Account tags and update behaviour:
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
"""

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol

from stock_agent.broker import Account
from stock_agent.margin_capacity import FxToUsd, MarginCapacity, MarginRegime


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
    if not raw:
        return None
    try:
        if raw.isascii() and raw.isdecimal():
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        value = datetime.fromisoformat(raw)
        return value if value.utcoffset() is not None else None
    except (OverflowError, OSError, ValueError):
        return None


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
    regime_key = "".join(ch for ch in (scalar("TradingType-S") or "").lower() if ch.isalnum())
    regime = {
        "cash": MarginRegime.CASH,
        "regt": MarginRegime.REG_T,
        "regtmargin": MarginRegime.REG_T,
        "portfoliomargin": MarginRegime.PORTFOLIO,
    }.get(regime_key)
    readiness = {v.strip().casefold() for (tag, _), v in fields.items() if tag == "AccountReady"}
    foreign_balances = [
        _number(raw) for (tag, currency), raw in fields.items()
        if tag in {"CashBalance", "TotalCashBalance", "TotalCashValue"}
        and currency not in {"", "BASE", "USD"}
    ]
    foreign_debt_or_unknown = any(v is None or v < 0 for v in foreign_balances)
    foreign_cash_present = any(v is not None and v > 0 for v in foreign_balances)
    settled = money("SettledCash", tighter="min")
    if not any(tag in {"SettledCash", "SettledCash-S"} for tag, _ in fields):
        if (isinstance(usd_ledger_cash, Decimal) and usd_ledger_cash.is_finite()
                and isinstance(unsettled_usd_debits, Decimal) and unsettled_usd_debits.is_finite()
                and unsettled_usd_debits >= 0):
            settled = usd_ledger_cash - unsettled_usd_debits
    if foreign_cash_present:
        # Neither a base-currency converted balance nor foreign cash may
        # collateralize an implicit USD loan. Require actual USD cash evidence.
        usd_cash = _number(fields.get(("CashBalance", "USD")))
        if usd_cash is None and isinstance(usd_ledger_cash, Decimal) and usd_ledger_cash.is_finite():
            usd_cash = usd_ledger_cash
        settled = None if usd_cash is None or settled is None else min(usd_cash, settled)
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
        lookahead_next_change=_transition(scalar("LookAheadNextChange")),
        sma=money("SMA", tighter="min"), cushion=_number(scalar("Cushion")),
        securities_excess=securities_excess,
        day_trades_remaining=int(count) if count is not None and count == count.to_integral_value() else None,
        foreign_cash_present=foreign_cash_present,
        ready=(not conflict and not foreign_debt_or_unknown and readiness <= {"true", "1"}
               and scalar("BaseCurrency") in {None, "USD"}
               and (("ExcessLiquidity-S", "USD") not in fields or securities_excess is not None)),
        fx_rates=fx_rates,
    )
    # Keep raw broker equity/cash even when the detailed capacity is incomplete.
    # No fake Alpaca multiplier, overnight BP, or options-specific buying power.
    return Account(
        id=next(iter(accounts)), equity=equity, cash=cash, status="active",
        buying_power=capacity.buying_power or 0, initial_margin=capacity.initial_margin,
        maintenance_margin=capacity.maintenance_margin, sma=capacity.sma, margin_capacity=capacity,
    )
