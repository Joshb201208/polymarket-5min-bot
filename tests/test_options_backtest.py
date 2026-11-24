"""Backtest harness, offline: cache/budget/token hygiene, normalisation, fills,
payoff bounds, engine timing and exits, metrics, walk-forward, CLI.
All data is synthetic (tests/options_backtest_synth.py)."""

from __future__ import annotations

import gzip
import json
from dataclasses import replace
from datetime import date, timedelta

import pytest

from stock_agent.options_backtest import __main__ as cli
from stock_agent.options_backtest import families, metrics, walkforward
from stock_agent.options_backtest.datasource import SeriesFeatures, percentile_rank
from stock_agent.options_backtest.engine import Trade, payoff_bounds, run
from stock_agent.options_backtest.families import Exits, Features, Template
from stock_agent.options_backtest.fills import BASE, NATURAL, FillModel, Leg, admit_entry, execute, leg_price
from stock_agent.options_backtest.normalize import OptionQuote, as_decimal, rows_to_chains
from stock_agent.options_backtest.orats_hist import (
    BudgetExceeded,
    OratsError,
    OratsHistClient,
    RequestBudget,
    cache_key,
    httpx_fetch,
    plan_requests,
)
from tests.options_backtest_synth import bs, make_chain, path_source, weekdays

TOKEN = "synthetic-token-0000"


class FakeFetch:
    def __init__(self, rows_by_endpoint=None):
        self.calls: list[tuple[str, dict]] = []
        self.rows = rows_by_endpoint or {}

    def __call__(self, endpoint, params):
        self.calls.append((endpoint, dict(params)))
        return {"data": self.rows.get(endpoint, [{"ticker": params.get("ticker"), "tradeDate": "2024-01-02"}])}


# ------------------------------------------------------------------ client
def test_cache_hit_does_not_refetch(tmp_path):
    f = FakeFetch()
    c = OratsHistClient(tmp_path, None, f, min_interval_s=0)
    a = c.get("/hist/dailies", ticker="SPY")
    b = c.get("/hist/dailies", ticker="SPY")
    assert a == b and len(f.calls) == 1 and c.hits == 1 and c.misses == 1


def test_offline_client_never_fetches(tmp_path):
    f = FakeFetch()
    c = OratsHistClient(tmp_path, None, f, offline=True)
    with pytest.raises(OratsError):
        c.get("/hist/dailies", ticker="SPY")
    assert f.calls == []


def test_budget_refuses_over_run_cap_and_monthly_share(tmp_path):
    b = RequestBudget(tmp_path / "meter.json", monthly_allowance=10, run_cap=3)
    c = OratsHistClient(tmp_path, b, FakeFetch(), min_interval_s=0)
    for t in ("A", "B", "C"):
        c.get("/hist/dailies", ticker=t)
    with pytest.raises(BudgetExceeded):
        c.get("/hist/dailies", ticker="D")
    b2 = RequestBudget(tmp_path / "meter.json", monthly_allowance=10, run_cap=100)  # new run, same month
    c2 = OratsHistClient(tmp_path, b2, FakeFetch(), min_interval_s=0)
    for t in ("D", "E", "F", "G", "H"):
        c2.get("/hist/dailies", ticker=t)  # 3 + 5 = 8 = 80% of 10
    with pytest.raises(BudgetExceeded):
        c2.get("/hist/dailies", ticker="I")
    assert b2.used_in_month() == 8


def test_token_never_in_key_cache_or_error(tmp_path, monkeypatch):
    assert cache_key("/hist/strikes", {"ticker": "SPY", "token": TOKEN}) == cache_key("/hist/strikes",
                                                                                     {"ticker": "SPY"})
    c = OratsHistClient(tmp_path, None, FakeFetch(), min_interval_s=0)
    c.get("/hist/dailies", ticker="SPY")
    for p in tmp_path.rglob("*.gz"):
        assert TOKEN not in gzip.open(p, "rt").read()

    import httpx

    class Resp:
        status_code = 403

    monkeypatch.setenv("ORATS_API_TOKEN", TOKEN)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    with pytest.raises(OratsError) as e:
        httpx_fetch()("/hist/dailies", {"ticker": "SPY"})
    assert TOKEN not in str(e.value) and "api.orats.io" not in str(e.value)

    def boom(*a, **k):
        raise httpx.ConnectError(f"https://api.orats.io/datav2/hist/dailies?token={TOKEN}")

    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(OratsError) as e:
        httpx_fetch()("/hist/dailies", {"ticker": "SPY"})
    assert TOKEN not in str(e.value) and e.value.__cause__ is None


def test_missing_token_is_refused_before_any_request(monkeypatch):
    import httpx

    monkeypatch.delenv("ORATS_API_TOKEN", raising=False)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("no request without a token"))
    with pytest.raises(OratsError):
        httpx_fetch()("/hist/dailies", {"ticker": "SPY"})


def test_plan_requests_counts_batches():
    p = plan_requests(25, 100, series_endpoints=5)
    assert p == {"chain_requests": 300, "series_requests": 125, "total": 425}


# ------------------------------------------------------------------ normalise
def test_rows_to_chains_put_delta_and_units():
    rows = [{"ticker": "SPY", "tradeDate": "2024-01-02", "expirDate": "2024-02-16", "strike": 100,
             "stockPrice": 100, "callBidPrice": 2.0, "callAskPrice": 2.2, "putBidPrice": 1.8, "putAskPrice": 2.0,
             "callOpenInterest": 500, "putOpenInterest": 400, "delta": 0.55, "callMidIv": 20.0, "putMidIv": 0,
             "smvVol": 0.21}]
    ch = rows_to_chains(rows)[("SPY", date(2024, 1, 2))]
    c = ch.get(date(2024, 2, 16), "call", 100)
    p = ch.get(date(2024, 2, 16), "put", 100)
    assert c.delta == 0.55 and p.delta == pytest.approx(-0.45)
    assert c.iv == pytest.approx(0.20) and p.iv == pytest.approx(0.21)
    assert p.oi == 400 and ch.spot == 100
    assert as_decimal(35) == pytest.approx(0.35) and as_decimal(0.35) == 0.35


# ------------------------------------------------------------------ fills
def _q(bid, ask, oi=1000, side_right="call"):
    return OptionQuote("SPY", date(2024, 1, 2), date(2024, 2, 16), 100.0, side_right, bid, ask, 1, 1, oi, 1,
                       0.5, 0.2, 100.0)


def test_leg_price_fraction_and_execute_signs():
    q = _q(1.00, 1.20)
    assert leg_price(q, "buy", 0.75) == pytest.approx(1.15)
    assert leg_price(q, "sell", 0.75) == pytest.approx(1.05)
    net, fees = execute([_q(2.00, 2.20), _q(1.00, 1.20)], ["buy", "sell"], [1, 1], 1, BASE)  # k=0.66
    assert net == pytest.approx((2.00 + 0.66 * 0.2) - (1.20 - 0.66 * 0.2))
    assert 0.08 < fees < 0.09  # 2 x (ORF + OCC + CAT) + tiny SEC on the sell
    net_nat, _ = execute([_q(2.00, 2.20), _q(1.00, 1.20)], ["buy", "sell"], [1, 1], 1, NATURAL)
    assert net_nat == pytest.approx(1.20)
    _, floored = execute([_q(2.00, 2.20)], ["buy"], [1], 2, FillModel("x", 0.5, fee_floor=0.65))
    assert floored == pytest.approx(1.30)


def test_admit_entry_rules():
    assert admit_entry(_q(1.0, 1.1), "buy") is None
    assert admit_entry(_q(1.0, 1.3), "buy") == "wide_leg"
    assert admit_entry(_q(1.0, 1.1, oi=50), "buy") == "low_oi"
    assert admit_entry(_q(1.0, 1.1, oi=None), "sell") == "no_oi_short"
    assert admit_entry(_q(1.2, 1.1), "buy") == "crossed"
    assert admit_entry(None, "buy") == "missing"


# ------------------------------------------------------------------ payoff
def test_payoff_bounds_families():
    assert payoff_bounds((Leg("call", 100, "buy"), Leg("call", 110, "sell")), 4.0) == (400.0, 600.0)
    ml, mp = payoff_bounds((Leg("put", 100, "sell"), Leg("put", 95, "buy")), -1.5)
    assert (ml, mp) == (pytest.approx(350.0), pytest.approx(150.0))
    condor = (Leg("put", 90, "buy"), Leg("put", 95, "sell"), Leg("call", 105, "sell"), Leg("call", 110, "buy"))
    assert payoff_bounds(condor, -2.0) == (pytest.approx(300.0), pytest.approx(200.0))
    assert payoff_bounds((Leg("call", 100, "buy"), Leg("put", 100, "buy")), 6.0) == (600.0, None)
    assert payoff_bounds((Leg("call", 100, "sell"),), -2.0)[0] == float("inf")


# ------------------------------------------------------------------ engine
def _always(f, i, fc):
    return True


def _template(**exit_kw) -> Template:
    base = families.TEMPLATES["long_call"]
    return replace(base, family="test_call", gate=_always, exits=replace(Exits(0.50, "debit", 0.50), **exit_kw))


def test_entry_is_next_session_not_signal_day():
    ds = path_source(date(2024, 1, 1), [100.0] * 40)
    r = run([_template()], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1])
    assert r.trades, r.skips
    assert r.trades[0].entry_date == ds.trading_days[1]


def test_gate_reads_signal_day_features_only():
    seen = []

    def gate(f, i, fc):
        seen.append(f.spot)
        return False

    ds = path_source(date(2024, 1, 1), [100.0 + k for k in range(10)])
    run([replace(_template(), gate=gate)], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1])
    assert seen == [100.0 + k for k in range(9)]  # never the last day's value: it has no next session in range


def test_target_and_stop_exits_on_moves():
    up = path_source(date(2024, 1, 1), [100.0, 100.0] + [112.0] * 30)
    t = run([_template()], ["SPY"], up, start=up.trading_days[0], end=up.trading_days[-1]).trades[0]
    assert t.reason == "target" and t.exit_date == up.trading_days[2] and t.pnl > 0
    down = path_source(date(2024, 1, 1), [100.0, 100.0] + [92.0] * 30)
    t = run([_template()], ["SPY"], down, start=down.trading_days[0], end=down.trading_days[-1]).trades[0]
    assert t.reason == "stop" and t.pnl < 0 and t.r < -0.5 + 0.1


def test_t_minus_two_exit_before_expiry():
    ds = path_source(date(2024, 1, 1), [100.0] * 60)
    tpl = _template(profit_frac=None, stop_frac=None)
    t = run([tpl], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1]).trades[0]
    assert t.reason == "t_minus"
    sessions_left = sum(1 for d in ds.trading_days if t.exit_date < d <= t.expiry)
    assert sessions_left == 2


def test_expiry_settles_at_intrinsic_on_real_close():
    ds = path_source(date(2024, 1, 1), [100.0] * 60)
    tpl = _template(profit_frac=None, stop_frac=None, t_minus_sessions=0)
    tr = run([tpl], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1])
    t = tr.trades[0]
    ds.spots[t.expiry] = 130.0  # move the close on expiry day only
    tr = run([tpl], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1])
    t = tr.trades[0]
    strike = t.legs[0].strike
    assert t.reason == "expiry" and t.exit_net == pytest.approx(-(130.0 - strike))
    assert t.pnl == pytest.approx((-t.entry_net + 130.0 - strike) * 100 - t.fees)


def _fixed_put_spread(chain, _d):
    e = families._nearest_expiry(chain, 24, 45, 32)
    k = 5.0 * round(chain.spot * 0.95 / 5.0)
    return e, (Leg("put", k, "sell"), Leg("put", k - 5.0, "buy"))


def test_short_leg_deep_itm_is_assigned_and_flattened_next_session():
    ds = path_source(date(2024, 1, 1), [100.0, 100.0, 100.0] + [60.0] * 40)
    pcs = families.TEMPLATES["put_credit_spread"]
    tpl = replace(pcs, family="test_pcs", gate=_always, blocks_on_earnings=False, pick=_fixed_put_spread,
                  exits=replace(pcs.exits, stop_frac=None, short_abs_delta_exit=None))
    r = run([tpl], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1])
    t = r.trades[0]
    assert t.reason == "assigned" and t.assigned and r.events[("test_pcs", "early_assignment")] >= 1
    # short 95 put delivered at 95, flattened at 60; long 90 put sold on the snapshot
    # exit friction on the deep ITM long leg may push slightly past the stated max loss
    assert -t.max_loss - 60.0 <= t.pnl <= -0.9 * t.max_loss


def test_assignment_pnl_is_signed_when_price_recovers_next_session():
    ds = path_source(date(2024, 1, 1), [100.0, 100.0, 100.0, 60.0, 100.0] + [100.0] * 40)
    pcs = families.TEMPLATES["put_credit_spread"]
    tpl = replace(pcs, family="test_pcs", gate=_always, blocks_on_earnings=False, pick=_fixed_put_spread,
                  exits=replace(pcs.exits, stop_frac=None, short_abs_delta_exit=None))
    t = run([tpl], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1]).trades[0]
    assert t.reason == "assigned" and t.exit_date == ds.trading_days[3]
    # delivered at 95, flattened at 100 next session: a gain on the stock, minus the long put sold cheap-ish
    assert t.pnl > 0


def test_missing_snapshot_delays_but_does_not_invent_a_price():
    ds = path_source(date(2024, 1, 1), [100.0, 100.0] + [112.0] * 30)
    ds.drop_chain.add(ds.trading_days[2])
    t = run([_template()], ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1]).trades[0]
    assert t.exit_date == ds.trading_days[3]


def test_every_backtested_family_runs_on_synthetic_chain():
    n = 140
    spots = [100.0 + 5.0 * ((k // 20) % 2) for k in range(n)]
    feats = Features(spot=100.0, ma20=100.0, ma50=101.0, closes_below_ma50=3, ret5=-0.03, iv_pct_1y=0.7,
                     fcst=((30, 0.16), (37, 0.16), (44, 0.16)))
    ds = path_source(date(2024, 1, 1), spots, features_fn=lambda d, s: replace(feats, spot=s), step=1.0)
    r = run(list(families.TEMPLATES.values()), ["SPY"], ds, start=ds.trading_days[0], end=ds.trading_days[-1])
    fams = {t.family for t in r.trades}
    for t in r.trades:
        assert t.max_loss > 0 and t.pnl >= -t.max_loss * 1.5 - 5
        assert t.entry_date < t.exit_date <= t.expiry
    # long-vol families need F > I (closed here).
    assert {"long_call", "long_put", "call_debit_spread", "iron_condor", "index_put_hedge"} <= fams, \
        dict(r.skips)
    assert "put_credit_spread" in fams or r.skips[("put_credit_spread", "credit_floor")] > 0


def test_bs_put_call_parity_sanity():
    c, _ = bs("call", 100, 100, 0.25, 0.2)
    p, _ = bs("put", 100, 100, 0.25, 0.2)
    assert c == pytest.approx(p)
    ch = make_chain("SPY", date(2024, 1, 2), 100.0)
    assert ch.expiries()[0].weekday() == 4


# ------------------------------------------------------------------ metrics
def _trade(r, d0, days=5, reason="target", fam="x"):
    return Trade(fam, "SPY", d0, d0 + timedelta(days=days), d0 + timedelta(days=30), (), 1.0, -1.0, 0.0, 100.0,
                 None, r * 100.0, reason, days)


def test_family_stats_values():
    d = date(2024, 1, 1)
    ts = [_trade(1.0, d), _trade(-0.5, d + timedelta(days=10), reason="stop"), _trade(0.5, d + timedelta(days=20)),
          _trade(-1.0, d + timedelta(days=30), reason="stop")]
    s = metrics.family_stats("x", ts, n_boot=200)
    assert s.n == 4 and s.win_rate == 0.5
    assert s.expectancy_r == pytest.approx(0.0) and s.profit_factor == pytest.approx(1.0)
    assert s.worst_r == -1.0 and s.max_drawdown == pytest.approx(1000.0)  # +1, -0.5, +0.5, -1 at $1,000
    assert s.stop_rate == 0.5 and s.peak_risk == 1000.0
    assert s.by_year == {2024: (4, 0.0)}
    assert s.r_ci_low <= 0 <= s.r_ci_high


def test_bootstrap_is_seeded():
    v = [0.1, -0.2, 0.3, 0.05, -0.1]
    assert metrics.bootstrap_ci(v, n_boot=300) == metrics.bootstrap_ci(v, n_boot=300)


def test_evidence_verdict():
    d = date(2024, 1, 1)
    good = metrics.family_stats("x", [_trade(0.2 if k % 3 else -0.1, d + timedelta(days=k)) for k in range(120)])
    bad_nat = metrics.family_stats("x", [_trade(-0.02, d + timedelta(days=k)) for k in range(120)])
    assert metrics.evidence_verdict(good, good)[0] in ("pass", "strong")
    assert metrics.evidence_verdict(good, bad_nat)[0] == "fail"
    small = metrics.family_stats("x", [_trade(0.2, d)])
    assert metrics.evidence_verdict(small, None)[0] == "insufficient"


# ------------------------------------------------------------------ walk-forward
def test_exit_variants_capped_and_playbook_first():
    for t in families.TEMPLATES.values():
        vs = walkforward.exit_variants(t)
        assert 1 < len(vs) <= walkforward.MAX_VARIANTS and vs[0] is t


def test_walk_forward_only_reports_out_of_sample_and_needs_train_n():
    def trades_by_year(r_by_year):
        out = []
        for y, r in r_by_year.items():
            out += [_trade(r, date(y, 1, 2) + timedelta(days=3 * k)) for k in range(30)]
        return out

    v0 = trades_by_year({2019: 0.1, 2020: 0.1, 2021: 0.1, 2022: 0.1, 2023: 0.1, 2024: 0.1})
    v1 = trades_by_year({2019: 0.5, 2020: 0.5, 2021: 0.5, 2022: -0.5, 2023: -0.5, 2024: -0.5})
    wf = walkforward.walk_forward("x", [v0, v1], first_test_year=2022, last_test_end=date(2024, 12, 31),
                                  holdout_start=date(2024, 7, 1))
    assert [f.test_start.year for f in wf.folds] == [2022, 2023, 2024]
    assert wf.folds[0].chosen == 1  # best on 2019-2021
    assert all(t.entry_date.year == f.test_start.year for f in wf.folds for t in f.oos)
    assert all(t.entry_date < date(2024, 7, 1) for t in wf.oos_trades)
    assert wf.holdout is not None and all(t.entry_date >= date(2024, 7, 1) for t in wf.holdout.oos)
    assert wf.variants_tried == 2
    thin = walkforward.walk_forward("x", [v0, v1[:5]], first_test_year=2022, last_test_end=date(2023, 12, 31),
                                    holdout_start=None)
    assert all(f.chosen == 0 for f in thin.folds)


# ------------------------------------------------------------------ datasource features
def test_series_features_no_lookahead_and_split_guard():
    days = weekdays(date(2023, 1, 2), 300)
    dailies = [{"tradeDate": d.isoformat(), "unadjClsPx": 100.0 + (k % 2)} for k, d in enumerate(days)]
    ivr = [{"tradeDate": d.isoformat(), "iv": 20.0 if k < 299 else 40.0} for k, d in enumerate(days)]
    cores = [{"tradeDate": days[-1].isoformat(), "dtExM1": 30, "atmFcstIvM1": 18.0, "divDate": "2024-02-09",
              "divAmt": 0.5}]
    sf = SeriesFeatures(dailies, ivr, cores)
    f = sf.at(days[-1])
    assert f.ma20 == pytest.approx(100.5) and f.iv_pct_1y == 1.0  # today's iv against t-252..t-1 only
    assert f.fcst == ((30, 0.18),) and f.dividends == ((date(2024, 2, 9), 0.5),)
    split = SeriesFeatures(dailies, splits=[{"splitDate": days[-5].isoformat(), "divisor": 2}])
    assert split.at(days[-1]).ma20 is None and split.at(days[-30]).ma20 is not None
    assert sf.at(date(2023, 1, 1)) is None
    assert percentile_rank([0.1] * 10, 0.2) is None


# ------------------------------------------------------------------ CLI
def test_cli_plan_makes_no_request(capsys):
    assert cli.main(["plan", "--tickers", "SPY,QQQ", "--start", "2024-01-01", "--end", "2024-01-31"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["chain_requests"] == 23 and out["series_requests"] == 10


def test_cli_probe_records_shapes_with_fake_fetch(tmp_path):
    f = FakeFetch({"/hist/dailies": [{"ticker": "SPY", "tradeDate": "2007-01-03", "unadjClsPx": 100},
                                     {"ticker": "SPY", "tradeDate": "2024-01-02", "unadjClsPx": 200}]})
    c = OratsHistClient(tmp_path, RequestBudget(tmp_path / "m.json", 100, 4), f, min_interval_s=0)
    args = cli.argparse.Namespace(probe_day="2024-03-15")
    out = cli.cmd_probe(args, client=c)
    assert out["ticker_only_full_history"] is True and len(f.calls) == 4
    assert out["dailies_spy"]["fields"] == ["ticker", "tradeDate", "unadjClsPx"]


def test_cli_pull_refuses_over_budget_before_fetching_chains(tmp_path):
    days = weekdays(date(2024, 1, 1), 30)
    f = FakeFetch({"/hist/dailies": [{"tradeDate": d.isoformat(), "unadjClsPx": 100} for d in days]})
    c = OratsHistClient(tmp_path, RequestBudget(tmp_path / "m.json", 1000, 15), f, min_interval_s=0)
    args = cli.argparse.Namespace(tickers="SPY", start="2024-01-01", end="2024-03-01", dte="7,70")
    with pytest.raises(BudgetExceeded):
        cli.cmd_pull(args, client=c)
    assert not any(e == "/hist/strikes" for e, _ in f.calls)


def test_run_report_end_to_end_on_synthetic_source():
    n = 90
    ds = path_source(date(2024, 1, 1), [100.0 + (k % 7) for k in range(n)],
                     features_fn=lambda d, s: Features(spot=s, ma20=100.0))
    rep = cli.run_report(ds, ["SPY"], ds.trading_days[0], ds.trading_days[-1], holdout=None,
                         family_names=["long_call", "call_debit_spread"])
    assert set(rep["families"]) == {"long_call", "call_debit_spread"}
    for f in rep["families"].values():
        assert f["variants_tried"] <= 24 and f["verdict"][0] == "insufficient"
        assert set(f["playbook_rule_full_span"]) >= {"orats_fraction", "live_limit", "natural"}
    md = cli.to_markdown(rep)
    assert "long_call" in md and "protective_put" in md


# ------------------------------------------------------------------ credit floor (K prelaunch adjustment)
def test_credit_floor_boundaries():
    from stock_agent.options_backtest.engine import credit_floor

    put = (Leg("put", 100, "sell"), Leg("put", 95, "buy"))
    call = (Leg("call", 100, "sell"), Leg("call", 105, "buy"))
    assert credit_floor("put_credit_spread", put) == pytest.approx(0.90)  # 0.18 x $5
    assert 0.90 >= credit_floor("put_credit_spread", put) - 1e-9
    assert 0.89 < credit_floor("put_credit_spread", put) - 1e-9
    assert credit_floor("call_credit_spread", call) == pytest.approx(0.85)  # K freeze 0.17 x $5
    assert 0.85 >= credit_floor("call_credit_spread", call) - 1e-9
    assert 0.84 < credit_floor("call_credit_spread", call) - 1e-9
    condor = (Leg("put", 90, "buy"), Leg("put", 95, "sell"), Leg("call", 105, "sell"), Leg("call", 110, "buy"))
    assert credit_floor("iron_condor", condor) == pytest.approx(1.25)
    assert credit_floor("long_call", (Leg("call", 100, "buy"),)) is None


def _fixed_credit_template(family, right, credit_quote):
    """A $5 vertical whose fill credit is set exactly by the synthetic quotes."""
    tpl = families.TEMPLATES[family]

    def pick(chain, _d):
        e = chain.expiries()[-1]
        k = 100.0
        lk = k - 5.0 if right == "put" else k + 5.0
        short = chain.get(e, right, k)
        long_ = chain.get(e, right, lk)
        chain.quotes[(e, right, k)] = replace(short, bid=credit_quote + 1.0, ask=credit_quote + 1.0)
        chain.quotes[(e, right, lk)] = replace(long_, bid=1.0, ask=1.0)
        return e, (Leg(right, k, "sell"), Leg(right, lk, "buy"))

    return replace(tpl, family=family, gate=_always, blocks_on_earnings=False, pick=pick)


@pytest.mark.parametrize("family,right,credit,opens", [
    ("put_credit_spread", "put", 0.90, True),
    ("put_credit_spread", "put", 0.89, False),
    ("call_credit_spread", "call", 0.85, True),
    ("call_credit_spread", "call", 0.84, False),
])
def test_credit_floor_applies_at_fill_price(family, right, credit, opens):
    ds = path_source(date(2024, 1, 1), [100.0] * 12)
    r = run([_fixed_credit_template(family, right, credit)], ["SPY"], ds, start=ds.trading_days[0],
            end=ds.trading_days[3])
    opened = r.skips[(family, "credit_floor")] == 0 and not r.skips[(family, "no_selection")]
    assert opened is opens, dict(r.skips)
    if not opens:
        assert r.skips[(family, "credit_floor")] >= 1


def test_credit_floor_reject_is_named_not_no_selection():
    tpl = families.TEMPLATES["call_credit_spread"]
    ch = make_chain("SPY", date(2024, 1, 2), 100.0, step=1.0, vol=0.15)
    got = tpl.pick(ch, date(2024, 1, 2))
    assert got == "credit_floor"  # flat 15% vol: best call credit is ~0.18 x width
