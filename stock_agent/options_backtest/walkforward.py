"""Rolling walk-forward: train 3 years, test the next 1, step 1 year; a final
holdout (default 2024-07-01 onward) is evaluated once with the variant chosen on
the 3 years before it. Only out-of-sample trades are reported. Each variant is
simulated once over the full span and sliced by entry date, so the train window
never sees test-year exits beyond its own trades' data.

Variants per family: at most 24 (the count is printed with every result). Variant
0 is always the playbook v1 rule; a variant must beat it on train mean R with
n >= `min_train_n` to be chosen.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date

from stock_agent.options_backtest.engine import Trade
from stock_agent.options_backtest.families import Template

MAX_VARIANTS = 24


def exit_variants(t: Template) -> list[Template]:
    """Playbook rule first, then a small exit grid (profit-take x stop)."""
    if t.credit:
        profits, stops = (0.50, 0.35, 0.65), (1.0, 0.5, 1.5)
    else:
        profits, stops = (t.exits.profit_frac, 0.30, 0.75), (t.exits.stop_frac, 0.30, 0.65)
    out = [t]
    for p, s in itertools.product(profits, stops):
        if (p, s) == (t.exits.profit_frac, t.exits.stop_frac):
            continue
        out.append(replace(t, exits=replace(t.exits, profit_frac=p, stop_frac=s),
                           params={**t.params, "profit_frac": p, "stop_frac": s}))
    return out[:MAX_VARIANTS]


@dataclass
class Fold:
    test_start: date
    test_end: date
    chosen: int
    train_n: int
    train_mean_r: float
    oos: list[Trade]


@dataclass
class WalkForward:
    family: str
    variants_tried: int
    folds: list[Fold]
    holdout: Fold | None

    @property
    def oos_trades(self) -> list[Trade]:
        return [t for f in self.folds for t in f.oos]


def _mean_r(ts: Sequence[Trade]) -> float:
    return sum(t.r for t in ts) / len(ts) if ts else float("-inf")


def _choose(per_variant: Sequence[Sequence[Trade]], lo: date, hi: date, min_n: int) -> tuple[int, int, float]:
    base = [t for t in per_variant[0] if lo <= t.entry_date < hi]
    best = (0, len(base), _mean_r(base))
    for k, ts in enumerate(per_variant[1:], start=1):
        tr = [t for t in ts if lo <= t.entry_date < hi]
        m = _mean_r(tr)
        if len(tr) >= min_n and m > best[2]:
            best = (k, len(tr), m)
    return best


def walk_forward(family: str, per_variant: Sequence[Sequence[Trade]], *, first_test_year: int,
                 last_test_end: date, holdout_start: date | None = date(2024, 7, 1), train_years: int = 3,
                 min_train_n: int = 20) -> WalkForward:
    folds: list[Fold] = []
    y = first_test_year
    stop = holdout_start or last_test_end
    while date(y, 1, 1) < stop:
        lo, ts_, te = date(y - train_years, 1, 1), date(y, 1, 1), min(date(y + 1, 1, 1), stop)
        k, n, m = _choose(per_variant, lo, ts_, min_train_n)
        folds.append(Fold(ts_, te, k, n, m, [t for t in per_variant[k] if ts_ <= t.entry_date < te]))
        y += 1
    hold = None
    if holdout_start is not None:
        lo = date(holdout_start.year - train_years, holdout_start.month, holdout_start.day)
        k, n, m = _choose(per_variant, lo, holdout_start, min_train_n)
        hold = Fold(holdout_start, last_test_end, k, n, m,
                    [t for t in per_variant[k] if holdout_start <= t.entry_date <= last_test_end])
    return WalkForward(family, len(per_variant), folds, hold)


def run_variants(t: Template, simulate: Callable[[Template], list[Trade]]) -> list[list[Trade]]:
    return [simulate(v) for v in exit_variants(t)]
