"""Wave-1 family rule tables as frozen data (slice K playbook_rules.md v1, transcribed by A).

Only this module holds the numbers; nothing parses the playbook text. Units:
deltas are absolute, widths and prices are dollars per share, fractions are of
spot, credit or debit as named. Policy version for every family is
``fam/<family>@1``. The four legacy families keep the executable 691e98a
behaviour (OptionsSettings) and are not re-tabled here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from stock_agent.options_families import Family

POLICY_REV = 1
CONDOR_ETFS: frozenset[str] = frozenset({"SPY", "QQQ", "IWM"})
CONDOR_MAX_LEG_SPREAD = 0.03  # dollars, every condor leg
FRICTION_MAX_FRAC = 0.15  # expected friction <= 15% of target profit (new families only)
FEE_PER_CONTRACT = 0.65  # fees_v1 floor, each side, each contract
CROSS_LEG_SKEW_S = 30  # new families: max seconds between leg quote observations
MIN_HOLD_SESSIONS_BEYOND_EXIT = 5  # same buffer as legacy pick_expiry


@dataclass(frozen=True)
class DeltaBand:
    lo: float
    hi: float
    target: float

    def contains(self, d: float) -> bool:
        return self.lo - 1e-9 <= abs(d) <= self.hi + 1e-9

    def dist(self, d: float) -> float:
        return abs(abs(d) - self.target)


@dataclass(frozen=True)
class SelectionRule:
    min_dte: int
    max_dte: int
    target_dte: int
    short: DeltaBand | None = None  # credit shorts, or the long put of a hedge spread's short leg
    long: DeltaBand | None = None  # outright / straddle / hedge long leg
    wing_max_delta: float | None = None  # credit wings: abs delta <= this
    min_delta_gap: float = 0.0  # short minus wing abs delta
    max_width_pct: float | None = None  # of spot
    max_width_abs: float | None = None
    min_width_pct: float | None = None
    min_credit_frac: float | None = None  # of width (one wing for condor)
    max_debit_frac: float | None = None  # of width
    max_net_delta: float | None = None  # condor, per one-share unit
    min_strike_frac: float | None = None  # protective put strike >= frac x spot
    max_debit_notional_frac: float | None = None  # protective put debit <= frac x protected notional
    event_min_dte: int | None = None  # straddle/strangle event track
    event_max_dte: int | None = None
    event_sessions_after: int | None = None
    strangle_vs_straddle_max: float | None = None
    target_profit_frac: float = 0.5  # friction gate denominator: of credit / debit / max profit
    target_profit_of: str = "credit"  # credit | debit | max_profit


@dataclass(frozen=True)
class ExitRule:
    take_profit_frac: float | None = None  # of credit, debit or max profit (see take_profit_of)
    take_profit_of: str = "credit"
    stop_frac: float | None = None  # debit families: fraction of debit lost
    stop_buyback_mult: float | None = None  # credit families: buyback cost >= mult x credit
    short_delta_exit: float | None = None
    max_sessions: int | None = None
    min_calendar_dte: int | None = None  # exit at <= this many calendar DTE
    event_exit: bool = False  # close on the first tradable session after the event
    premium_drawdown_closes: bool = True  # hedges: False


CREDIT_VERTICAL = SelectionRule(
    min_dte=24, max_dte=45, target_dte=32, short=DeltaBand(0.16, 0.27, 0.22), wing_max_delta=0.18,
    min_delta_gap=0.04, max_width_pct=0.06, max_width_abs=10.0, min_credit_frac=0.17,
    target_profit_frac=0.5, target_profit_of="credit")
# K prelaunch floors (playbook_rules.md): calls 0.17, puts 0.18 x width at the worst rung.
PUT_CREDIT_VERTICAL = replace(CREDIT_VERTICAL, min_credit_frac=0.18)
CREDIT_EXIT = ExitRule(take_profit_frac=0.5, take_profit_of="credit", stop_buyback_mult=2.0,
                       short_delta_exit=0.40, max_sessions=10, min_calendar_dte=7)

SELECTION: dict[Family, SelectionRule] = {
    Family.PUT_CREDIT_SPREAD: PUT_CREDIT_VERTICAL,
    Family.CALL_CREDIT_SPREAD: CREDIT_VERTICAL,
    Family.IRON_CONDOR: SelectionRule(
        min_dte=25, max_dte=45, target_dte=35, short=DeltaBand(0.12, 0.23, 0.17), wing_max_delta=None,
        max_width_pct=0.06, max_width_abs=10.0, min_credit_frac=0.25, max_net_delta=0.12,
        target_profit_frac=0.5, target_profit_of="credit"),
    Family.LONG_STRADDLE: SelectionRule(
        min_dte=21, max_dte=45, target_dte=30, long=DeltaBand(0.40, 0.60, 0.50),
        event_min_dte=7, event_max_dte=21, event_sessions_after=3,
        target_profit_frac=0.45, target_profit_of="debit"),
    Family.LONG_STRANGLE: SelectionRule(
        min_dte=21, max_dte=45, target_dte=30, long=DeltaBand(0.28, 0.40, 0.34),
        event_min_dte=7, event_max_dte=21, event_sessions_after=3, strangle_vs_straddle_max=0.80,
        target_profit_frac=0.45, target_profit_of="debit"),
    Family.PROTECTIVE_PUT: SelectionRule(
        min_dte=30, max_dte=60, target_dte=45, long=DeltaBand(0.25, 0.45, 0.35), min_strike_frac=0.88,
        max_debit_notional_frac=0.015, target_profit_frac=1.0, target_profit_of="debit"),
    Family.INDEX_PUT_HEDGE: SelectionRule(
        min_dte=30, max_dte=60, target_dte=45, long=DeltaBand(0.40, 0.60, 0.50),
        short=DeltaBand(0.12, 0.28, 0.20), min_width_pct=0.03, max_width_pct=0.10, max_debit_frac=0.50,
        target_profit_frac=0.60, target_profit_of="max_profit"),
}

EXITS: dict[Family, ExitRule] = {
    Family.PUT_CREDIT_SPREAD: CREDIT_EXIT,
    Family.CALL_CREDIT_SPREAD: CREDIT_EXIT,
    Family.IRON_CONDOR: CREDIT_EXIT,
    Family.LONG_STRADDLE: ExitRule(take_profit_frac=0.45, take_profit_of="debit", stop_frac=0.40,
                                   max_sessions=10, event_exit=True),
    Family.LONG_STRANGLE: ExitRule(take_profit_frac=0.45, take_profit_of="debit", stop_frac=0.40,
                                   max_sessions=10, event_exit=True),
    Family.PROTECTIVE_PUT: ExitRule(take_profit_frac=1.0, take_profit_of="debit", premium_drawdown_closes=False),
    Family.INDEX_PUT_HEDGE: ExitRule(take_profit_frac=0.60, take_profit_of="max_profit", min_calendar_dte=7,
                                     premium_drawdown_closes=False),
}

# promoted per-trade ceilings in basis points of equity (K); probation is one lot and <= 100 bps
PROMOTED_BPS: dict[Family, int] = {
    Family.LONG_CALL: 125, Family.LONG_PUT: 125,
    Family.CALL_DEBIT_SPREAD: 175, Family.PUT_DEBIT_SPREAD: 175,
    Family.PUT_CREDIT_SPREAD: 150, Family.CALL_CREDIT_SPREAD: 150,
    Family.IRON_CONDOR: 125, Family.LONG_STRADDLE: 125, Family.LONG_STRANGLE: 100,
    Family.PROTECTIVE_PUT: 100, Family.INDEX_PUT_HEDGE: 150,
}
PROBATION_BPS = 100
HARD_CAP_BPS = 300
