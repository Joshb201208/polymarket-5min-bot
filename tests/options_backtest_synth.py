"""Synthetic, deterministic option chains for the backtest harness tests.

Hand-made shapes only: Black-Scholes at a flat round vol, zero rate, strikes every
$5, Friday expiries, a fixed relative spread. No vendor data.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from stock_agent.options_backtest.families import Features
from stock_agent.options_backtest.normalize import Chain, OptionQuote


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs(right: str, s: float, k: float, t: float, vol: float) -> tuple[float, float]:
    """(price, delta) with zero rate and no dividend."""
    if t <= 0:
        intr = max(s - k, 0.0) if right == "call" else max(k - s, 0.0)
        d = (1.0 if s > k else 0.0) if right == "call" else (-1.0 if s < k else 0.0)
        return intr, d
    sd = vol * math.sqrt(t)
    d1 = (math.log(s / k) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    if right == "call":
        return s * _ncdf(d1) - k * _ncdf(d2), _ncdf(d1)
    return k * _ncdf(-d2) - s * _ncdf(-d1), _ncdf(d1) - 1.0


def weekdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def make_chain(ticker: str, day: date, spot: float, *, vol: float = 0.20, rel_spread: float = 0.04,
               max_dte: int = 70, oi: int = 1000, step: float = 5.0, skew: float = 0.0) -> Chain:
    quotes: dict = {}
    lo = step * math.floor(spot * 0.5 / step)
    hi = step * math.ceil(spot * 1.6 / step)
    e = day + timedelta(days=(4 - day.weekday()) % 7 or 7)
    while (e - day).days <= max_dte:
        t = (e - day).days / 365.0
        k = lo
        while k <= hi:
            for right in ("call", "put"):
                kv = max(vol * (1.0 + skew * (spot - k) / spot), 0.05)
                px, dl = bs(right, spot, k, t, kv)
                half = max(px * rel_spread / 2, 0.01)
                bid = round(max(px - half, 0.0), 2)
                ask = round(px + half, 2)
                quotes[(e, right, float(k))] = OptionQuote(ticker, day, e, float(k), right, bid, ask, 10, 10, oi,
                                                           100, dl, kv, spot)
            k += step
        e += timedelta(days=7)
    return Chain(ticker, day, spot, quotes)


@dataclass
class SynthSource:
    """DataSource over a spot path. `features_fn(day, spot)` overrides the default."""
    ticker: str
    trading_days: list[date]
    spots: dict[date, float]
    vol: float = 0.20
    step: float = 5.0
    skew: float = 0.0
    features_fn: Callable[[date, float], Features] | None = None
    drop_chain: set[date] = field(default_factory=set)
    _cache: dict = field(default_factory=dict)

    def chain(self, ticker: str, day: date) -> Chain | None:
        if ticker != self.ticker or day not in self.spots or day in self.drop_chain:
            return None
        if day not in self._cache:
            self._cache[day] = make_chain(ticker, day, self.spots[day], vol=self.vol, step=self.step,
                                          skew=self.skew)
        return self._cache[day]

    def features(self, ticker: str, day: date) -> Features | None:
        if ticker != self.ticker or day not in self.spots:
            return None
        s = self.spots[day]
        if self.features_fn:
            return self.features_fn(day, s)
        return Features(spot=s, ma20=s)

    def close(self, ticker: str, day: date) -> float | None:
        return self.spots.get(day) if ticker == self.ticker else None


def path_source(start: date, spots: Sequence[float], **kw) -> SynthSource:
    days = weekdays(start, len(spots))
    return SynthSource("SPY", days, dict(zip(days, spots)), **kw)
