"""Options-desk family names and enums (INTERFACES.md §2). Values are used verbatim
by the ledger, cards, risk and the idea funnel; never rename a value."""

from __future__ import annotations

from enum import StrEnum


class Family(StrEnum):
    LONG_CALL = "long_call"
    LONG_PUT = "long_put"
    CALL_DEBIT_SPREAD = "call_debit_spread"
    PUT_DEBIT_SPREAD = "put_debit_spread"
    PUT_CREDIT_SPREAD = "put_credit_spread"
    CALL_CREDIT_SPREAD = "call_credit_spread"
    IRON_CONDOR = "iron_condor"
    LONG_STRADDLE = "long_straddle"
    LONG_STRANGLE = "long_strangle"
    PROTECTIVE_PUT = "protective_put"
    INDEX_PUT_HEDGE = "index_put_hedge"
    # wave 2: registered, never opens in this PR
    IRON_BUTTERFLY = "iron_butterfly"
    CASH_SECURED_PUT = "cash_secured_put"
    COVERED_CALL = "covered_call"
    COLLAR = "collar"
    # wave 3
    CALENDAR = "calendar"
    DIAGONAL = "diagonal"
    # adopted shapes with a bounded payoff only
    CUSTOM = "custom"


class View(StrEnum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    RANGE = "range"
    LONG_VOL = "long_vol"
    PROTECT = "protect"


class Role(StrEnum):
    DIRECTIONAL = "directional"
    VOLATILITY = "volatility"
    INCOME = "income"
    HEDGE = "hedge"
    OVERLAY = "overlay"


class Stage(StrEnum):
    PROBATION = "probation"
    ACTIVE = "active"
    DEMOTED = "demoted"
    PAUSED = "paused"
    KILLED = "killed"


LEGACY_FAMILIES: tuple[Family, ...] = (
    Family.LONG_CALL, Family.LONG_PUT, Family.CALL_DEBIT_SPREAD, Family.PUT_DEBIT_SPREAD,
)

# Structure.strategy (old string, still written for the R8 mirror) -> Family
LEGACY_STRATEGY: dict[str, Family] = {
    "long_call": Family.LONG_CALL,
    "long_put": Family.LONG_PUT,
    "bull_call_spread": Family.CALL_DEBIT_SPREAD,
    "bear_put_spread": Family.PUT_DEBIT_SPREAD,
}
STRATEGY_FOR_FAMILY: dict[Family, str] = {v: k for k, v in LEGACY_STRATEGY.items()}

WAVE: dict[Family, int] = {
    **{f: 1 for f in (
        Family.LONG_CALL, Family.LONG_PUT, Family.CALL_DEBIT_SPREAD, Family.PUT_DEBIT_SPREAD,
        Family.PUT_CREDIT_SPREAD, Family.CALL_CREDIT_SPREAD, Family.IRON_CONDOR,
        Family.LONG_STRADDLE, Family.LONG_STRANGLE, Family.PROTECTIVE_PUT, Family.INDEX_PUT_HEDGE)},
    **{f: 2 for f in (Family.IRON_BUTTERFLY, Family.CASH_SECURED_PUT, Family.COVERED_CALL, Family.COLLAR)},
    Family.CALENDAR: 3,
    Family.DIAGONAL: 3,
    Family.CUSTOM: 0,
}

INDEX_HEDGE_UNDERLYINGS: frozenset[str] = frozenset({"SPY", "QQQ", "IWM"})


def family_of(strategy: str | None, family: str | None = None) -> Family | None:
    """Family of a stored structure: the explicit field wins, else the legacy strategy."""
    for raw in (family, strategy):
        if not raw:
            continue
        try:
            return Family(raw)
        except ValueError:
            if raw in LEGACY_STRATEGY:
                return LEGACY_STRATEGY[raw]
    return None
