"""Per-family backtest statistics.

R = trade P&L / stated max loss per unit. Drawdown and capital are computed at a
fixed risk of `risk_per_trade` dollars per trade (default 1% of $100,000), so
families with different max losses compare on one scale.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, asdict

from stock_agent.options_backtest.engine import Trade


@dataclass(frozen=True)
class Stats:
    family: str
    n: int
    win_rate: float
    avg_win: float  # dollars per unit
    avg_loss: float  # dollars per unit, negative
    expectancy: float  # dollars per unit
    expectancy_r: float
    r_ci_low: float
    r_ci_high: float
    profit_factor: float | None
    worst_r: float
    max_drawdown: float  # dollars at fixed risk per trade
    peak_risk: float  # dollars at fixed risk per trade (max concurrent trades x risk)
    avg_risk: float
    avg_sessions: float
    stop_rate: float
    assignment_rate: float
    exit_delay_rate: float
    by_year: dict[int, tuple[int, float]]  # year -> (n, mean R)

    def as_dict(self) -> dict:
        return asdict(self)


def bootstrap_ci(values: Sequence[float], *, n_boot: int = 2000, seed: int = 7,
                 alpha: float = 0.05) -> tuple[float, float]:
    if not values:
        return (0.0, 0.0)
    rng = random.Random(seed)
    k = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(k)) / k for _ in range(n_boot))
    lo = means[int(alpha / 2 * n_boot)]
    hi = means[min(int((1 - alpha / 2) * n_boot), n_boot - 1)]
    return lo, hi


def family_stats(family: str, trades: Sequence[Trade], *, risk_per_trade: float = 1000.0,
                 n_boot: int = 2000) -> Stats:
    ts = sorted(trades, key=lambda t: (t.exit_date, t.entry_date, t.ticker))
    n = len(ts)
    if n == 0:
        return Stats(family, 0, 0, 0, 0, 0, 0, 0, 0, None, 0, 0, 0, 0, 0, 0, 0, 0, {})
    wins = [t.pnl for t in ts if t.pnl > 0]
    losses = [t.pnl for t in ts if t.pnl <= 0]
    rs = [t.r for t in ts]
    lo, hi = bootstrap_ci(rs, n_boot=n_boot)
    eq = peak = dd = 0.0
    for r in rs:
        eq += r * risk_per_trade
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    # concurrent open trades by day (entry inclusive, exit exclusive)
    events = sorted([(t.entry_date, 1) for t in ts] + [(t.exit_date, -1) for t in ts], key=lambda x: (x[0], x[1]))
    cur = mx = 0
    weighted = 0.0
    last = None
    for day, step in events:
        if last is not None:
            weighted += cur * (day - last).days
        cur += step
        mx = max(mx, cur)
        last = day
    span = max((ts[-1].exit_date - min(t.entry_date for t in ts)).days, 1)
    by_year: dict[int, list[float]] = defaultdict(list)
    for t in ts:
        by_year[t.entry_date.year].append(t.r)
    gross_loss = -sum(losses)
    return Stats(
        family=family, n=n, win_rate=len(wins) / n,
        avg_win=sum(wins) / len(wins) if wins else 0.0,
        avg_loss=sum(losses) / len(losses) if losses else 0.0,
        expectancy=sum(t.pnl for t in ts) / n, expectancy_r=sum(rs) / n, r_ci_low=lo, r_ci_high=hi,
        profit_factor=(sum(wins) / gross_loss) if gross_loss > 0 else None,
        worst_r=min(rs), max_drawdown=dd, peak_risk=mx * risk_per_trade,
        avg_risk=weighted / span * risk_per_trade,
        avg_sessions=sum(t.sessions for t in ts) / n,
        stop_rate=sum(t.reason == "stop" for t in ts) / n,
        assignment_rate=sum(t.assigned for t in ts) / n,
        exit_delay_rate=sum(t.exit_delays > 0 for t in ts) / n,
        by_year={y: (len(v), sum(v) / len(v)) for y, v in sorted(by_year.items())},
    )


def by_family(trades: Iterable[Trade], **kw) -> dict[str, Stats]:
    groups: dict[str, list[Trade]] = defaultdict(list)
    for t in trades:
        groups[t.family].append(t)
    return {f: family_stats(f, ts, **kw) for f, ts in sorted(groups.items())}


def evidence_verdict(base: Stats, natural: Stats | None, *, min_n: int = 100) -> tuple[str, str]:
    """Backtest bar for leaving one-lot probation on evidence (proposal, lead to confirm):
    out-of-sample n >= 100, mean R > 0 after fees at the base fill, mean R >= -0.005
    at the natural fill. A positive bootstrap lower bound is reported as 'strong'."""
    if base.n < min_n:
        return "insufficient", f"n={base.n} < {min_n}"
    if base.expectancy_r <= 0:
        return "fail", f"mean R {base.expectancy_r:+.3f} <= 0 at base fill"
    if natural is not None and natural.expectancy_r < -0.005:
        return "fail", f"mean R {natural.expectancy_r:+.3f} < -0.005 at natural fill"
    if base.r_ci_low > 0:
        return "strong", f"mean R {base.expectancy_r:+.3f}, 95% CI low {base.r_ci_low:+.3f}"
    return "pass", f"mean R {base.expectancy_r:+.3f}, 95% CI low {base.r_ci_low:+.3f}"
