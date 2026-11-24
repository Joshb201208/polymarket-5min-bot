"""Wave 1 family templates for the backtest: entry gate, leg selection, exits.

Numbers are playbook_rules.md v1 (strategy_analyst, 24 Nov 2026), simplified where a
live input cannot exist in history; every simplification is named in `PROXIES`.
`protective_put` is not backtested standalone: it is judged on book stress
reduction (plan R6), not on its own expectancy.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date

from stock_agent.options_backtest.fills import Leg, admit_entry
from stock_agent.options_backtest.normalize import Chain, OptionQuote

PROXIES = {
    "directional_thesis": "legacy four families need an equity research verdict, which has no history; "
                          "proxy = completed 20-close MA (bull: spot >= MA20, bear: spot <= MA20)",
    "event_track": "long_vol_event_v1 needs a calendar known in advance; only long_vol_cheap_v1 is replayed",
    "macro_buffer": "ETF CPI/FOMC/jobs buffer is not replayed (no dated macro calendar in the harness)",
    "flow": "Unusual Whales ranking is optional in every rule and is not replayed",
}


@dataclass(frozen=True)
class Features:
    """Inputs known at the close of the signal day (no look-ahead)."""
    spot: float
    ma20: float | None = None  # completed closes t-19..t
    ma50: float | None = None
    closes_below_ma50: int = 0  # consecutive completed closes below MA50
    ret5: float | None = None  # 5-session return
    iv_pct_1y: float | None = None  # own percentile from iv30 history t-252..t-1, 0..1
    fcst: tuple[tuple[int, float], ...] = ()  # (days to expiry, ATM forecast vol), decimals
    earnings: tuple[date, ...] = ()  # actual dates (conservative: unknown-in-advance dates still block)
    dividends: tuple[tuple[date, float], ...] = ()  # (ex-date, amount)


@dataclass(frozen=True)
class Exits:
    profit_frac: float | None  # of credit (credit families) / of debit (debit families) / of max profit
    profit_basis: str  # "credit" | "debit" | "max_profit"
    stop_frac: float | None  # credit: buyback >= (1+stop) x credit -> loss = stop x credit; debit: loss frac
    max_sessions: int | None = None
    min_calendar_dte: int | None = None
    short_abs_delta_exit: float | None = None
    t_minus_sessions: int = 2


@dataclass(frozen=True)
class Template:
    family: str
    credit: bool
    dte: tuple[int, int, int]  # min, max, target (calendar days)
    exits: Exits
    gate: Callable[[Features, float | None, float | None], bool]  # (features, I, F)
    # (expiry, legs), None (nothing admissible) or a named reject such as "credit_floor"
    pick: Callable[[Chain, date], tuple[date, tuple[Leg, ...]] | str | None]
    blocks_on_earnings: bool = False
    underlyings: frozenset[str] | None = None
    params: dict = field(default_factory=dict)


# ------------------------------------------------------------------ helpers
def _nearest_expiry(chain: Chain, lo: int, hi: int, target: int) -> date | None:
    best = None
    for e in chain.expiries():
        d = (e - chain.trade_date).days
        if lo <= d <= hi:
            key = (abs(d - target), e)
            if best is None or key < best[0]:
                best = (key, e)
    return best[1] if best else None


def _atm(side: Sequence[OptionQuote], spot: float) -> OptionQuote | None:
    return min(side, key=lambda q: (abs(q.strike - spot), q.strike), default=None)


def _by_delta(side: Sequence[OptionQuote], lo: float, hi: float, target: float, sell: bool) -> OptionQuote | None:
    ok = [q for q in side if q.delta is not None and lo <= abs(q.delta) <= hi
          and admit_entry(q, "sell" if sell else "buy") is None]
    return min(ok, key=lambda q: (abs(abs(q.delta) - target), q.strike), default=None)


def atm_iv(chain: Chain, expiry: date) -> float | None:
    vals = []
    for right in ("call", "put"):
        q = _atm(chain.side(expiry, right), chain.spot)
        if q is not None and q.iv:
            vals.append(q.iv)
    return sum(vals) / len(vals) if vals else None


def forecast_for(f: Features, dte: int) -> float | None:
    """Nearest-maturity ORATS ATM forecast within +/-10 DTE (playbook evidence clocks)."""
    best = min(f.fcst, key=lambda x: abs(x[0] - dte), default=None)
    if best is None or abs(best[0] - dte) > 10 or best[1] <= 0:
        return None
    return best[1]


# ------------------------------------------------------------------ pickers
def _pick_single(right: str, dte: tuple[int, int, int]):
    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        q = _atm(chain.side(e, right), chain.spot) if e else None
        if q is None or admit_entry(q, "buy"):
            return None
        return e, (Leg(right, q.strike, "buy"),)
    return pick


def _pick_debit_spread(right: str, dte):
    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        if e is None:
            return None
        side = chain.side(e, right)
        lq = _atm(side, chain.spot)
        if lq is None or admit_entry(lq, "buy"):
            return None
        lo_w, hi_w = 0.05 * chain.spot, 0.12 * chain.spot
        cands = [q for q in side if (q.strike > lq.strike if right == "call" else q.strike < lq.strike)
                 and lo_w <= abs(q.strike - lq.strike) <= hi_w and admit_entry(q, "sell") is None]
        sq = min(cands, key=lambda q: abs(q.strike - lq.strike), default=None)
        if sq is None:
            return None
        width = abs(sq.strike - lq.strike)
        if lq.mid - sq.mid > 0.5 * width:  # reward/risk >= 1
            return None
        return e, (Leg(right, lq.strike, "buy"), Leg(right, sq.strike, "sell"))
    return pick


def _vertical_credit(chain: Chain, e: date, right: str, short_rng, min_credit_frac: float,
                     width: float | None = None) -> tuple[OptionQuote, OptionQuote] | str | None:
    """Best admissible (short, long) pair; "credit_floor" if pairs existed but all
    failed only the minimum mid credit (the fill-price floor is re-checked in the engine)."""
    side = chain.side(e, right)
    floor_failed = False
    sq = _by_delta(side, *short_rng, sell=True)
    if sq is None:
        return None
    max_w = min(0.06 * chain.spot, 10.0)
    further = [q for q in side if (q.strike < sq.strike if right == "put" else q.strike > sq.strike)]
    further.sort(key=lambda q: abs(q.strike - sq.strike))
    for lq in further:
        w = abs(lq.strike - sq.strike)
        if width is not None and abs(w - width) > 1e-9:
            continue
        if w > max_w + 1e-9:
            break
        if lq.delta is None or abs(lq.delta) > 0.18 or abs(sq.delta) - abs(lq.delta) < 0.04:
            continue
        if admit_entry(lq, "buy"):
            continue
        if sq.mid - lq.mid < min_credit_frac * w - 1e-9:
            floor_failed = True
            continue
        return sq, lq
    return "credit_floor" if floor_failed else None


# Minimum credit as a share of width (playbook_rules K prelaunch adjustment, 24 Nov 2026):
# put spreads 0.18 (0.22 was infeasible under downside skew); call spreads 0.17 (K freeze: 0.22 passed
# 0/144 synthetic call grids); condor 0.25 x wing. All at the worst rung.
MIN_CREDIT_FRAC = {"put_credit_spread": 0.18, "call_credit_spread": 0.17, "iron_condor": 0.25}


def _pick_credit(right: str, dte):
    frac = MIN_CREDIT_FRAC["put_credit_spread" if right == "put" else "call_credit_spread"]

    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        if e is None:
            return None
        got = _vertical_credit(chain, e, right, (0.16, 0.27, 0.22), frac)
        if got is None or isinstance(got, str):
            return got
        sq, lq = got
        return e, (Leg(right, sq.strike, "sell"), Leg(right, lq.strike, "buy"))
    return pick


def _pick_condor(dte):
    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        if e is None:
            return None
        p = _vertical_credit(chain, e, "put", (0.12, 0.23, 0.17), 0.0)
        if p is None or isinstance(p, str):
            return p
        w = abs(p[0].strike - p[1].strike)
        c = _vertical_credit(chain, e, "call", (0.12, 0.23, 0.17), 0.0, width=w)
        if c is None or isinstance(c, str):
            return c
        credit = (p[0].mid - p[1].mid) + (c[0].mid - c[1].mid)
        if credit < MIN_CREDIT_FRAC["iron_condor"] * w - 1e-9:
            return "credit_floor"
        return e, (Leg("put", p[1].strike, "buy"), Leg("put", p[0].strike, "sell"),
                Leg("call", c[0].strike, "sell"), Leg("call", c[1].strike, "buy"))
    return pick


def _pick_straddle(dte):
    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        if e is None:
            return None
        cq = _atm(chain.side(e, "call"), chain.spot)
        if cq is None:
            return None
        pq = chain.get(e, "put", cq.strike)
        for q in (cq, pq):
            if q is None or admit_entry(q, "buy") or q.delta is None or not 0.40 <= abs(q.delta) <= 0.60:
                return None
        return e, (Leg("call", cq.strike, "buy"), Leg("put", cq.strike, "buy"))
    return pick


def _pick_strangle(dte):
    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        if e is None:
            return None
        cq = _by_delta([q for q in chain.side(e, "call") if q.strike > chain.spot], 0.28, 0.40, 0.34, sell=False)
        pq = _by_delta([q for q in chain.side(e, "put") if q.strike < chain.spot], 0.28, 0.40, 0.34, sell=False)
        if cq is None or pq is None:
            return None
        return e, (Leg("call", cq.strike, "buy"), Leg("put", pq.strike, "buy"))
    return pick


def _pick_index_hedge(dte):
    def pick(chain: Chain, _d: date):
        e = _nearest_expiry(chain, *dte)
        if e is None:
            return None
        side = chain.side(e, "put")
        lq = _by_delta(side, 0.40, 0.60, 0.50, sell=False)
        sq = _by_delta([q for q in side if lq and q.strike < lq.strike], 0.12, 0.28, 0.20, sell=True)
        if lq is None or sq is None:
            return None
        w = lq.strike - sq.strike
        if not 0.03 * chain.spot <= w <= 0.10 * chain.spot or lq.mid - sq.mid > 0.5 * w:
            return None
        return e, (Leg("put", lq.strike, "buy"), Leg("put", sq.strike, "sell"))
    return pick


# ------------------------------------------------------------------ gates
def _bull(f: Features, _i, _f) -> bool:
    return f.ma20 is not None and f.spot >= f.ma20


def _bear(f: Features, _i, _f) -> bool:
    return f.ma20 is not None and f.spot <= f.ma20


def _short_var(min_gap: float, min_ratio: float, min_pct: float):
    def g(f: Features, i: float | None, fc: float | None) -> bool:
        return (i is not None and fc is not None and f.iv_pct_1y is not None
                and i - fc >= min_gap and i / fc >= min_ratio and f.iv_pct_1y >= min_pct)
    return g


def _put_credit_gate(f, i, fc):
    return _short_var(0.03, 1.12, 0.55)(f, i, fc) and _bull(f, i, fc)


def _call_credit_gate(f, i, fc):
    return _short_var(0.03, 1.12, 0.55)(f, i, fc) and _bear(f, i, fc)


def _condor_gate(f, i, fc):
    return (_short_var(0.04, 1.15, 0.60)(f, i, fc) and f.ma20 is not None
            and abs(f.spot / f.ma20 - 1.0) <= 0.04)


def _long_vol_cheap_gate(f, i, fc):
    return (i is not None and fc is not None and f.iv_pct_1y is not None and f.iv_pct_1y <= 0.40
            and fc - i >= 0.02 and fc / i >= 1.10)


def _hedge_gate(f, _i, _f):
    return f.closes_below_ma50 >= 2 or (f.ret5 is not None and f.ret5 <= -0.02)


LEGACY = (21, 45, 35)
LEGACY_SINGLE_EXITS = Exits(0.50, "debit", 0.50)
LEGACY_SPREAD_EXITS = Exits(0.50, "max_profit", 0.50)
CREDIT_EXITS = Exits(0.50, "credit", 1.0, max_sessions=10, min_calendar_dte=7, short_abs_delta_exit=0.40)
LONG_VOL_EXITS = Exits(0.45, "debit", 0.40, max_sessions=10)
HEDGE_EXITS = Exits(0.60, "max_profit", None, min_calendar_dte=7)

TEMPLATES: dict[str, Template] = {t.family: t for t in (
    Template("long_call", False, LEGACY, LEGACY_SINGLE_EXITS, _bull, _pick_single("call", LEGACY)),
    Template("long_put", False, LEGACY, LEGACY_SINGLE_EXITS, _bear, _pick_single("put", LEGACY)),
    Template("call_debit_spread", False, LEGACY, LEGACY_SPREAD_EXITS, _bull, _pick_debit_spread("call", LEGACY)),
    Template("put_debit_spread", False, LEGACY, LEGACY_SPREAD_EXITS, _bear, _pick_debit_spread("put", LEGACY)),
    Template("put_credit_spread", True, (24, 45, 32), CREDIT_EXITS, _put_credit_gate,
             _pick_credit("put", (24, 45, 32)), blocks_on_earnings=True),
    Template("call_credit_spread", True, (24, 45, 32), CREDIT_EXITS, _call_credit_gate,
             _pick_credit("call", (24, 45, 32)), blocks_on_earnings=True),
    Template("iron_condor", True, (25, 45, 35), CREDIT_EXITS, _condor_gate, _pick_condor((25, 45, 35)),
             blocks_on_earnings=True),
    Template("long_straddle", False, (21, 45, 30), LONG_VOL_EXITS, _long_vol_cheap_gate,
             _pick_straddle((21, 45, 30)), blocks_on_earnings=True),
    Template("long_strangle", False, (21, 45, 30), LONG_VOL_EXITS, _long_vol_cheap_gate,
             _pick_strangle((21, 45, 30)), blocks_on_earnings=True),
    Template("index_put_hedge", False, (30, 60, 45), HEDGE_EXITS, _hedge_gate, _pick_index_hedge((30, 60, 45)),
             underlyings=frozenset({"SPY", "QQQ", "IWM"})),
)}

NOT_BACKTESTED = {"protective_put": "judged on book stress reduction and premium budget (plan R6)"}
