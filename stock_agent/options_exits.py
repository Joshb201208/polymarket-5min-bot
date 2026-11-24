"""Exit rules per family (INTERFACES.md §8). Pure.

Legacy four: ``exit_reason_v2`` returns exactly ``options_policy.exit_reason``
on the same inputs (it delegates). New families follow K's priority:
time / event deadlines -> dividend or short-extrinsic risk -> thesis/mandate
-> numeric stop -> numeric target. A missing mark never fires a numeric rule.

Signs: ``net_open_ps`` + debit / - credit; ``value_ps`` is the signed close
cash flow (+ we receive); P&L per share = value_ps - net_open_ps.
"""

from __future__ import annotations

from dataclasses import dataclass

from stock_agent.options_families import Family
from stock_agent.options_policy import ExitInputs, ExitReason, exit_reason
from stock_agent.options_registry import REGISTRY
from stock_agent.options_settings import OptionsSettings
from stock_agent.options_tables import ExitRule


@dataclass(frozen=True)
class ExitState:
    family: Family
    net_open_ps: float
    value_ps: float | None
    max_profit: float | None  # dollars per unit
    max_loss: float  # dollars per unit
    trading_days_to_expiry: int | None
    calendar_dte: int | None
    sessions_held: int = 0
    short_deltas: tuple[float, ...] = ()
    event_passed: bool | None = None  # event track: release happened and first session reached
    event_deadline: bool = False  # a newly confirmed event falls before the next close
    thesis_broken: bool = False
    mandate_active: bool = True  # hedges
    monetize_allowed: bool = False  # protective put
    coverage_ok: bool = True  # protective put: still owns >= 100 shares per contract
    ex_div_risk: bool = False
    short_extrinsic_breached: bool = False  # short extrinsic <= 0.10 with strike breached
    legacy: ExitInputs | None = None  # required for the four legacy families


def exit_reason_v2(x: ExitState, s: OptionsSettings) -> ExitReason | None:
    spec = REGISTRY[x.family]
    if spec.legacy:
        if x.legacy is None:
            raise ValueError("legacy family needs legacy ExitInputs")
        return exit_reason(x.legacy, s)
    rule = spec.exits
    if rule is None:
        return ExitReason.TIME_EXIT  # no tested exit table (wave 2/3, custom): get out by the time rule
    return _new(x, rule, s)


def _new(x: ExitState, rule: ExitRule, s: OptionsSettings) -> ExitReason | None:
    # 1. time and known event deadlines (unknown distance counts as due)
    if x.trading_days_to_expiry is None or x.trading_days_to_expiry <= s.exit_trading_days_before_expiry:
        return ExitReason.TIME_EXIT
    if rule.min_calendar_dte is not None and (x.calendar_dte is None or x.calendar_dte <= rule.min_calendar_dte):
        return ExitReason.DTE_EXIT
    if x.event_deadline:
        return ExitReason.EVENT_EXIT
    if rule.event_exit and x.event_passed:
        return ExitReason.EVENT_EXIT
    # 2. assignment hazards on short legs
    if x.ex_div_risk:
        return ExitReason.EX_DIVIDEND
    if x.short_extrinsic_breached:
        return ExitReason.SHORT_EXTRINSIC
    # 3. thesis / mandate / coverage
    if x.thesis_broken:
        return ExitReason.THESIS_BREAK
    if x.family in (Family.PROTECTIVE_PUT, Family.INDEX_PUT_HEDGE) and not x.mandate_active:
        return ExitReason.MANDATE_END
    if x.family is Family.PROTECTIVE_PUT and not x.coverage_ok:
        return ExitReason.COVERAGE
    if rule.short_delta_exit is not None and any(abs(d) >= rule.short_delta_exit - 1e-9 for d in x.short_deltas):
        return ExitReason.SHORT_DELTA
    if rule.max_sessions is not None and x.sessions_held >= rule.max_sessions:
        return ExitReason.MAX_HOLD
    # 4. numeric: stop before target (ties reduce risk); a missing mark never fires
    if x.value_ps is None:
        return None
    pnl = x.value_ps - x.net_open_ps
    credit = max(-x.net_open_ps, 0.0)
    debit = max(x.net_open_ps, 0.0)
    if rule.stop_buyback_mult is not None and credit > 0 and -x.value_ps >= rule.stop_buyback_mult * credit - 1e-9:
        return ExitReason.LOSS_LIMIT
    if rule.stop_frac is not None and debit > 0 and -pnl >= rule.stop_frac * debit - 1e-9:
        return ExitReason.LOSS_LIMIT
    if rule.take_profit_frac is not None:
        if x.family is Family.PROTECTIVE_PUT and not x.monetize_allowed:
            return None
        base = {"credit": credit, "debit": debit,
                "max_profit": None if x.max_profit is None else x.max_profit / 100}[rule.take_profit_of]
        if base and base > 0 and pnl >= rule.take_profit_frac * base - 1e-9:
            return ExitReason.PROFIT_TARGET
    return None
