"""Day-by-day options backtest on end-of-day snapshots.

Timing (no look-ahead): the gate reads the signal day t (features from completed
closes and the t snapshot); selection and the entry fill use the next snapshot
t+1. Exits are checked once per snapshot; a move through a stop between
snapshots is filled at the later snapshot, so gap losses show.

Order of exit checks per snapshot (playbook_rules.md exit priority):
1. early assignment: a short leg in the money with extrinsic < $0.05, or a short
   call in the money with extrinsic below a dividend going ex on the next session
   -> the short settles at intrinsic on the NEXT session's spot (delivered stock
   flattened there), the other legs close at the model price on this snapshot;
2. time: T-2 trading sessions before expiry, family max sessions, min calendar DTE;
3. short-leg |delta| exit;
4. numeric target / stop on the mid mark.
A structure still open on expiry day settles at intrinsic on the real close
(`DataSource.close`), else the snapshot spot, flagged.
"""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from stock_agent.options_backtest.families import (
    MIN_CREDIT_FRAC,
    Features,
    Template,
    _nearest_expiry,
    atm_iv,
    forecast_for,
)
from stock_agent.options_backtest.fills import BASE, FillModel, Leg, admit_exit, execute
from stock_agent.options_backtest.normalize import Chain, OptionQuote

MULT = 100


class DataSource(Protocol):
    trading_days: Sequence[date]

    def chain(self, ticker: str, day: date) -> Chain | None: ...

    def features(self, ticker: str, day: date) -> Features | None: ...

    def close(self, ticker: str, day: date) -> float | None: ...


@dataclass
class Trade:
    family: str
    ticker: str
    entry_date: date
    exit_date: date
    expiry: date
    legs: tuple[Leg, ...]
    entry_net: float  # signed per share, +debit / -credit
    exit_net: float  # signed per share to close, +debit paid / -credit received
    fees: float
    max_loss: float  # dollars per unit
    max_profit: float | None
    pnl: float  # dollars per unit after fees
    reason: str
    sessions: int
    assigned: bool = False
    exit_delays: int = 0
    settled_on_snapshot_spot: bool = False

    @property
    def r(self) -> float:
        return self.pnl / self.max_loss if self.max_loss > 0 else 0.0


@dataclass
class RunResult:
    trades: list[Trade]
    skips: Counter = field(default_factory=Counter)
    events: Counter = field(default_factory=Counter)


@dataclass
class _Pos:
    t: Template
    ticker: str
    expiry: date
    legs: tuple[Leg, ...]
    entry_i: int
    entry_date: date
    entry_net: float
    fees: float
    max_loss: float
    max_profit: float | None
    delays: int = 0


def intrinsic(right: str, strike: float, spot: float) -> float:
    return max(spot - strike, 0.0) if right == "call" else max(strike - spot, 0.0)


def payoff_bounds(legs: Sequence[Leg], net: float) -> tuple[float, float | None]:
    """(max loss, max profit or None if unbounded) in dollars per unit at expiry."""
    strikes = sorted({lg.strike for lg in legs})

    def pnl(s: float) -> float:
        v = sum((1 if lg.side == "buy" else -1) * lg.ratio * intrinsic(lg.right, lg.strike, s) for lg in legs)
        return (v - net) * MULT

    pts = [0.0, *strikes, strikes[-1] * 3]
    vals = [pnl(x) for x in pts]
    call_slope = sum((1 if lg.side == "buy" else -1) * lg.ratio for lg in legs if lg.right == "call")
    if call_slope < 0:
        return float("inf"), max(vals)
    max_profit = None if call_slope > 0 else max(vals)
    return max(-min(vals), 0.0), max_profit


def _quotes(chain: Chain, expiry: date, legs: Sequence[Leg]) -> list[OptionQuote | None]:
    return [chain.get(expiry, lg.right, lg.strike) for lg in legs]


def _sessions_until(days: Sequence[date], i: int, expiry: date) -> int:
    """Trading sessions after days[i] up to and including expiry."""
    return bisect.bisect_right(days, expiry) - (i + 1)


def run(templates: Iterable[Template], tickers: Iterable[str], ds: DataSource, *, start: date, end: date,
        model: FillModel = BASE) -> RunResult:
    templates = list(templates)
    tickers = list(tickers)
    all_days = list(ds.trading_days)
    days = [d for d in all_days if start <= d <= end]
    index = {d: k for k, d in enumerate(all_days)}
    res = RunResult(trades=[])
    open_: dict[tuple[str, str], _Pos] = {}
    for i, d in enumerate(days):
        gi = index[d]
        closed_today: set[tuple[str, str]] = set()
        for key, pos in list(open_.items()):
            tr = _manage(pos, d, gi, all_days, ds, model, res)
            if tr is not None:
                res.trades.append(tr)
                closed_today.add(key)
                del open_[key]
        if i == 0:
            continue
        sig = days[i - 1]
        for t in templates:
            for ticker in tickers:
                key = (t.family, ticker)
                if key in open_ or key in closed_today:
                    continue
                if t.underlyings is not None and ticker not in t.underlyings:
                    continue
                pos = _try_open(t, ticker, sig, d, gi, all_days, ds, model, res)
                if pos is not None:
                    open_[key] = pos
    for pos in open_.values():
        res.events[(pos.t.family, "open_at_end")] += 1
    return res


def _try_open(t: Template, ticker: str, sig: date, d: date, gi: int, days: Sequence[date], ds: DataSource,
              model: FillModel, res: RunResult) -> _Pos | None:
    f = ds.features(ticker, sig)
    ch_sig = ds.chain(ticker, sig)
    if f is None or ch_sig is None:
        res.skips[(t.family, "no_signal_data")] += 1
        return None
    e_sig = _nearest_expiry(ch_sig, *t.dte)
    iv = atm_iv(ch_sig, e_sig) if e_sig else None
    fc = forecast_for(f, (e_sig - sig).days) if e_sig else None
    if not t.gate(f, iv, fc):
        return None
    ch = ds.chain(ticker, d)
    picked = t.pick(ch, d) if ch is not None else None
    if picked is None or isinstance(picked, str):
        res.skips[(t.family, picked or "no_selection")] += 1
        return None
    expiry, legs = picked
    if t.blocks_on_earnings and any(sig < ed <= expiry for ed in f.earnings):
        res.skips[(t.family, "earnings_in_hold")] += 1
        return None
    if _sessions_until(days, gi, expiry) <= t.exits.t_minus_sessions + 5:
        res.skips[(t.family, "too_close_to_expiry")] += 1
        return None
    qs = _quotes(ch, expiry, legs)
    if any(q is None for q in qs):
        res.skips[(t.family, "no_selection")] += 1
        return None
    net, fees = execute(qs, [lg.side for lg in legs], [lg.ratio for lg in legs], 1, model)
    if (t.credit and net >= 0) or (not t.credit and net <= 0):
        res.skips[(t.family, "wrong_sign_after_fill")] += 1
        return None
    floor = credit_floor(t.family, legs)
    if t.credit and floor is not None and -net < floor - 1e-9:
        res.skips[(t.family, "credit_floor")] += 1  # passed at mid, failed at the modelled fill
        return None
    max_loss, max_profit = payoff_bounds(legs, net)
    if max_loss == float("inf") or max_loss <= 0:
        res.skips[(t.family, "unbounded")] += 1
        return None
    return _Pos(t, ticker, expiry, legs, gi, d, net, fees, max_loss, max_profit)


def credit_floor(family: str, legs: Sequence[Leg]) -> float | None:
    """Minimum credit per share at the fill: MIN_CREDIT_FRAC x the widest same-right wing."""
    frac = MIN_CREDIT_FRAC.get(family)
    if frac is None:
        return None
    widths = [abs(a.strike - b.strike) for a in legs for b in legs
              if a.right == b.right and a.side != b.side]
    return frac * max(widths) if widths else None


def _close_sides(legs: Sequence[Leg]) -> list[str]:
    return ["sell" if lg.side == "buy" else "buy" for lg in legs]


def _finish(pos: _Pos, d: date, gi: int, exit_net: float, fees: float, reason: str, **kw) -> Trade:
    pnl = (-pos.entry_net - exit_net) * MULT - pos.fees - fees
    return Trade(pos.t.family, pos.ticker, pos.entry_date, d, pos.expiry, pos.legs, pos.entry_net, exit_net,
                 pos.fees + fees, pos.max_loss, pos.max_profit, pnl, reason, gi - pos.entry_i,
                 exit_delays=pos.delays, **kw)


def _manage(pos: _Pos, d: date, gi: int, days: Sequence[date], ds: DataSource, model: FillModel,
            res: RunResult) -> Trade | None:
    fam = pos.t.family
    if d >= pos.expiry:
        spot = ds.close(pos.ticker, pos.expiry)
        flagged = spot is None
        if spot is None:
            ch = ds.chain(pos.ticker, d)
            spot = ch.spot if ch else None
        if spot is None:
            res.events[(fam, "expiry_without_price")] += 1
            return None
        value = sum((1 if lg.side == "buy" else -1) * lg.ratio * intrinsic(lg.right, lg.strike, spot)
                    for lg in pos.legs)
        res.events[(fam, "held_to_expiry")] += 1
        return _finish(pos, d, gi, -value, 0.0, "expiry", settled_on_snapshot_spot=flagged)
    ch = ds.chain(pos.ticker, d)
    if ch is None:
        res.events[(fam, "missing_snapshot")] += 1
        return None
    qs = _quotes(ch, pos.expiry, pos.legs)
    if any(q is None for q in qs):
        pos.delays += 1
        res.events[(fam, "missing_leg_quote")] += 1
        return None
    ex = pos.t.exits
    nxt = days[gi + 1] if gi + 1 < len(days) else None
    # 1. early assignment
    divs = ds.features(pos.ticker, d)
    for lg, q in zip(pos.legs, qs):
        if lg.side != "sell":
            continue
        intr = intrinsic(lg.right, lg.strike, ch.spot)
        if intr <= 0:
            continue
        extrinsic = q.mid - intr
        div_risk = (lg.right == "call" and divs is not None and nxt is not None
                    and any(dd == nxt and extrinsic < amt for dd, amt in divs.dividends))
        if extrinsic < 0.05 or div_risk:
            return _assigned(pos, lg, d, gi, nxt, ch, qs, ds, model, res)
    # 2-4. scheduled exits on the mid mark
    value_mid = sum((1 if lg.side == "buy" else -1) * lg.ratio * q.mid for lg, q in zip(pos.legs, qs))
    pnl_ps = value_mid - pos.entry_net
    reason = None
    if _sessions_until(days, gi, pos.expiry) <= ex.t_minus_sessions:
        reason = "t_minus"
    elif ex.max_sessions is not None and gi - pos.entry_i >= ex.max_sessions:
        reason = "max_sessions"
    elif ex.min_calendar_dte is not None and (pos.expiry - d).days <= ex.min_calendar_dte:
        reason = "min_dte"
    elif ex.short_abs_delta_exit is not None and any(
            lg.side == "sell" and q.delta is not None and abs(q.delta) >= ex.short_abs_delta_exit
            for lg, q in zip(pos.legs, qs)):
        reason = "short_delta"
    else:
        reason = _numeric(pos, pnl_ps)
    if reason is None:
        return None
    if any(admit_exit(q) for q in qs):
        pos.delays += 1
        res.events[(fam, "exit_delayed_bad_quote")] += 1
        return None
    exit_net, fees = execute(qs, _close_sides(pos.legs), [lg.ratio for lg in pos.legs], 1, model)
    return _finish(pos, d, gi, exit_net, fees, reason)


def _numeric(pos: _Pos, pnl_ps: float) -> str | None:
    ex = pos.t.exits
    if pos.t.credit:
        credit = -pos.entry_net
        if ex.profit_frac is not None and pnl_ps >= ex.profit_frac * credit:
            return "target"
        if ex.stop_frac is not None and pnl_ps <= -ex.stop_frac * credit:
            return "stop"
        return None
    debit = pos.entry_net
    if ex.profit_basis == "max_profit" and pos.max_profit is not None:
        if ex.profit_frac is not None and pnl_ps * MULT >= ex.profit_frac * pos.max_profit:
            return "target"
    elif ex.profit_frac is not None and pnl_ps >= ex.profit_frac * debit:
        return "target"
    if ex.stop_frac is not None and pnl_ps <= -ex.stop_frac * debit:
        return "stop"
    return None


def _assigned(pos: _Pos, short: Leg, d: date, gi: int, nxt: date | None, ch: Chain, qs, ds: DataSource,
              model: FillModel, res: RunResult) -> Trade:
    res.events[(pos.t.family, "early_assignment")] += 1
    nspot = None
    if nxt is not None:
        nspot = ds.close(pos.ticker, nxt)
        if nspot is None:
            nch = ds.chain(pos.ticker, nxt)
            nspot = nch.spot if nch else None
    spot = nspot if nspot is not None else ch.spot
    others = [(lg, q) for lg, q in zip(pos.legs, qs) if lg is not short]
    exit_net, fees = 0.0, 0.0
    if others:
        exit_net, fees = execute([q for _lg, q in others], _close_sides([lg for lg, _q in others]),
                                 [lg.ratio for lg, _q in others], 1, model)
    # stock delivered at the strike and flattened at the next session's price (signed: may gain)
    delivered = (spot - short.strike) if short.right == "call" else (short.strike - spot)
    exit_net += short.ratio * delivered
    return _finish(pos, d, gi, exit_net, fees, "assigned", assigned=True)
