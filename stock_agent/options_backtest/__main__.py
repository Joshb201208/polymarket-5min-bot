"""Command line for the options backtest (offline once the cache is filled).

    python -m stock_agent.options_backtest plan  --tickers SPY,QQQ --start 2020-01-01 --end 2026-10-30
    python -m stock_agent.options_backtest probe --cache DIR --plan live
    python -m stock_agent.options_backtest pull  --cache DIR --plan live --tickers ... --start ... --end ...
    python -m stock_agent.options_backtest run   --cache DIR --tickers ... --start ... --end ... --out report

`plan` makes no request (counts only; trading days approximated as weekdays).
`probe` spends at most 4 requests: dailies for SPY (ticker-only full history?),
one strikes day, one delisted ticker (TWTR), and records the shapes it saw.
`pull` refuses to start if the planned count exceeds the remaining allowance.
`run` never touches the network (client offline).
The token is read from ORATS_API_TOKEN by the fetch function and never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from stock_agent.options_backtest import families, metrics, walkforward
from stock_agent.options_backtest.engine import run
from stock_agent.options_backtest.fills import BASE, LIVE_LIMIT, NATURAL
from stock_agent.options_backtest.orats_hist import (
    PLAN_ALLOWANCE,
    BudgetExceeded,
    OratsError,
    OratsHistClient,
    RequestBudget,
    httpx_fetch,
    plan_requests,
)

SERIES = ("/hist/dailies", "/hist/ivrank", "/hist/cores", "/hist/earnings", "/hist/splits")
PROBE_DELISTED = "TWTR"


def _weekdays(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _client(args, *, offline: bool) -> OratsHistClient:
    cache = Path(args.cache)
    budget = None
    if not offline:
        allowance = PLAN_ALLOWANCE[args.plan]
        budget = RequestBudget(cache / "meter.json", allowance, args.run_cap)
    return OratsHistClient(cache, budget, None if offline else httpx_fetch(), offline=offline)


def cmd_plan(args) -> dict:
    tickers = args.tickers.split(",")
    n_days = len(_weekdays(date.fromisoformat(args.start), date.fromisoformat(args.end)))
    p = plan_requests(len(tickers), n_days, series_endpoints=len(SERIES))
    p["allowance_by_plan"] = PLAN_ALLOWANCE
    return p


def _shape(rows: list[dict]) -> dict:
    if not rows:
        return {"rows": 0}
    days = sorted(str(r.get("tradeDate", ""))[:10] for r in rows if r.get("tradeDate"))
    return {"rows": len(rows), "fields": sorted(rows[0].keys()),
            "first": days[0] if days else None, "last": days[-1] if days else None}


def cmd_probe(args, client: OratsHistClient | None = None) -> dict:
    c = client or _client(args, offline=False)
    out: dict = {}
    for name, call in (
        ("dailies_spy", lambda: c.series("/hist/dailies", "SPY")),
        ("strikes_spy_day", lambda: c.get("/hist/strikes", ticker="SPY", tradeDate=args.probe_day, dte="7,70")),
        ("dailies_delisted", lambda: c.series("/hist/dailies", PROBE_DELISTED)),
        ("cores_spy", lambda: c.series("/hist/cores", "SPY")),
    ):
        try:
            out[name] = _shape(call())
        except (OratsError, BudgetExceeded) as exc:
            out[name] = {"error": str(exc)}
    full = out.get("dailies_spy", {}).get("first")
    out["ticker_only_full_history"] = bool(full and full <= "2008-01-31")
    return out


def cmd_pull(args, client: OratsHistClient | None = None) -> dict:
    c = client or _client(args, offline=False)
    tickers = args.tickers.split(",")
    for t in sorted(set(tickers) | {"SPY"}):
        for ep in SERIES:
            c.series(ep, t)
    days = [d for d in _days_from_cache(c) if args.start <= d.isoformat() <= args.end]
    todo = [d for d in days if not all(
        c.cached("/hist/strikes", {"ticker": ",".join(b), "tradeDate": d.isoformat(), "dte": args.dte})
        for b in _batches(tickers))]
    need = len(todo) * len(_batches(tickers))
    if c.budget is not None:
        left = int(c.budget.monthly_allowance * c.budget.monthly_share) - c.budget.used_in_month()
        if need > min(left, c.budget.run_cap - c.budget.used_this_run):
            raise BudgetExceeded(f"pull needs {need} requests; {left} left this month, run cap {c.budget.run_cap}")
    for d in todo:
        c.strikes(tickers, d, dte=args.dte)
    return {"days": len(days), "fetched_days": len(todo), "requests": c.misses, "cache_hits": c.hits}


def _batches(tickers: list[str]) -> list[list[str]]:
    s = sorted(set(tickers))
    return [s[i:i + 10] for i in range(0, len(s), 10)]


def _days_from_cache(c: OratsHistClient) -> list[date]:
    from stock_agent.options_backtest.datasource import SeriesFeatures

    return SeriesFeatures(c.series("/hist/dailies", "SPY")).days


def run_report(ds, tickers: list[str], start: date, end: date, *, holdout: date | None,
               family_names: list[str] | None = None) -> dict:
    """All families, all fill models, walk-forward on the base model. Pure over `ds`."""
    names = family_names or sorted(families.TEMPLATES)
    report: dict = {"start": start.isoformat(), "end": end.isoformat(), "tickers": tickers,
                    "not_backtested": families.NOT_BACKTESTED, "proxies": families.PROXIES, "families": {}}
    for name in names:
        tpl = families.TEMPLATES[name]
        per_variant = walkforward.run_variants(
            tpl, lambda v: run([v], tickers, ds, start=start, end=end, model=BASE).trades)
        wf = walkforward.walk_forward(name, per_variant, first_test_year=start.year + 3, last_test_end=end,
                                      holdout_start=holdout)
        oos = metrics.family_stats(name, wf.oos_trades)
        by_model: dict = {}
        nat = None
        for m in (BASE, LIVE_LIMIT, NATURAL):
            r = run([tpl], tickers, ds, start=start, end=end, model=m)
            st = metrics.family_stats(name, r.trades)
            by_model[m.name] = st.as_dict()
            if m is BASE:
                by_model["skips"] = {k[1]: v for k, v in r.skips.items()}
            if m is NATURAL:
                nat = st
        verdict = metrics.evidence_verdict(oos, nat)
        report["families"][name] = {
            "variants_tried": wf.variants_tried,
            "folds": [{"test": f.test_start.isoformat(), "chosen": f.chosen, "train_n": f.train_n,
                       "oos_n": len(f.oos)} for f in wf.folds],
            "oos": oos.as_dict(),
            "holdout": metrics.family_stats(name, wf.holdout.oos).as_dict() if wf.holdout else None,
            "playbook_rule_full_span": by_model,
            "verdict": verdict,
        }
    return report


def to_markdown(rep: dict) -> str:
    lines = [f"# Options backtest {rep['start']} to {rep['end']}", "",
             "| family | variants | OOS n | OOS mean R | 95% CI | natural mean R (full span) | verdict |",
             "|---|---|---|---|---|---|---|"]
    for name, f in rep["families"].items():
        o, nat = f["oos"], f["playbook_rule_full_span"]["natural"]
        lines.append(f"| {name} | {f['variants_tried']} | {o['n']} | {o['expectancy_r']:+.3f} | "
                     f"{o['r_ci_low']:+.3f} to {o['r_ci_high']:+.3f} | {nat['expectancy_r']:+.3f} | "
                     f"{f['verdict'][0]}: {f['verdict'][1]} |")
    lines += ["", "Not backtested: " + "; ".join(f"{k} ({v})" for k, v in rep["not_backtested"].items())]
    return "\n".join(lines) + "\n"


def cmd_run(args) -> dict:
    from stock_agent.options_backtest.datasource import OratsCacheSource

    c = _client(args, offline=True)
    tickers = args.tickers.split(",")
    ds = OratsCacheSource(c, tickers, dte=args.dte)
    holdout = date.fromisoformat(args.holdout) if args.holdout else None
    rep = run_report(ds, tickers, date.fromisoformat(args.start), date.fromisoformat(args.end), holdout=holdout)
    out = Path(args.out)
    out.with_suffix(".json").write_text(json.dumps(rep, indent=1, default=str))
    out.with_suffix(".md").write_text(to_markdown(rep))
    return {"wrote": [str(out.with_suffix(".json")), str(out.with_suffix(".md"))]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stock_agent.options_backtest")
    ap.add_argument("cmd", choices=("plan", "probe", "pull", "run"))
    ap.add_argument("--tickers", default="SPY")
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--end", default="2026-10-30")
    ap.add_argument("--cache", default="data/orats_cache")
    ap.add_argument("--plan", default="live", choices=sorted(PLAN_ALLOWANCE))
    ap.add_argument("--run-cap", type=int, default=5000)
    ap.add_argument("--dte", default="7,70")
    ap.add_argument("--probe-day", default="2024-03-15")
    ap.add_argument("--holdout", default="2024-07-01")
    ap.add_argument("--out", default="options_backtest_report")
    args = ap.parse_args(argv)
    fn = {"plan": cmd_plan, "probe": cmd_probe, "pull": cmd_pull, "run": cmd_run}[args.cmd]
    try:
        print(json.dumps(fn(args), indent=1, default=str))
    except (OratsError, BudgetExceeded) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
