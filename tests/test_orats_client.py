"""Offline unit & integration tests for Slice E (`stock_agent/orats_client.py` + `http_safety.py`).

All test fixtures use hand-written synthetic round numbers only (R7 public-repo hygiene).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from stock_agent.health import HealthState, ProviderHealthRegistry
from stock_agent.http_safety import DataHttpClient, RedactingLogFilter, SafeHttpError, scrub_secrets
from stock_agent.orats_client import (
    MAX_PROVIDER_ROWS,
    BudgetPriority,
    OratsBudgetExhausted,
    OratsClient,
    OratsTier,
    QuoteGrade,
    StalenessLabel,
    classify_staleness,
    merge_quotes_for_chain,
    normalize_core_row,
    normalize_ivrank_row,
    normalize_option_delta,
    normalize_option_row,
    normalize_paired_strike_row,
    normalize_summary_row,
    probe_alpaca_opra_entitlement,
    resolve_quote_grade,
    to_vol_inputs,
    weakest,
)
from stock_agent.state_store import StateStore
from tests.fakes.base import json_response


# AWS documentation example id, split so the public source never holds a key-shaped token (R7 scan)
_FAKE_AKID = "AKIA" + "IOSFODNN7EXAMPLE"

def run(coro):
    return asyncio.run(coro)


def make_cfg(**overrides):
    defaults = {
        "MODE": "PAPER",
        "ALPACA_API_KEY": "test-alpaca-id",
        "ALPACA_SECRET_KEY": "test-alpaca-secret",
        "FINNHUB_API_KEY": "test-finnhub",
        "FMP_API_KEY": "test-fmp",
        "OPENAI_API_KEY": "test-openai",
        "PERPLEXITY_API_KEY": "",
        "ANTHROPIC_API_KEY": "",
        "ORATS_ENABLED": True,
        "ORATS_API_TOKEN": "synth-orats-token-9999",
        "STOCK_AGENT_CREDENTIAL_PROXY": False,
    }
    return SimpleNamespace(**(defaults | overrides))


# ---------------------------------------------------------------------------
# 1. Single normaliser: percent/decimal trap, put-delta trap, spot quarantine
# ---------------------------------------------------------------------------


def test_normaliser_converts_cores_and_ivrank_percents_while_keeping_percentiles_and_volume():
    ivrank = normalize_ivrank_row(
        {
            "ticker": "NVDA",
            "tradeDate": "2026-11-23",
            "iv": 42.5,
            "ivRank1m": 50.0,
            "ivPct1m": 55.0,
            "ivRank1y": 72.0,
            "ivPct1y": 80.0,
            "updatedAt": "2026-11-23T21:15:00Z",
        }
    )
    assert ivrank is not None
    assert ivrank.iv == pytest.approx(0.425)
    assert ivrank.iv_rank_1y == pytest.approx(72.0)
    assert ivrank.iv_pct_1y == pytest.approx(80.0)

    core = normalize_core_row(
        {
            "ticker": "NVDA",
            "tradeDate": "2026-11-23",
            "updatedAt": "2026-11-23T21:15:00Z",
            "pxAtmIv": 200.0,
            "nextErn": "2027-02-20",
            "nextErnTod": 3,
            "impErnMv": 7.5,
            "absAvgErnMv": 8.0,
            "ernMvStdv": 2.5,
            "ernDate1": "2026-11-20",
            "ernMv1": 5.0,
            "ernDate2": "2026-08-20",
            "ernMv2": -9.0,
            "ernDate3": "2026-05-20",
            "ernMv3": 7.0,
            "iv20d": 38.0,
            "iv30d": 40.0,
            "iv60d": 42.0,
            "exErnIv20d": 35.0,
            "exErnIv30d": 36.0,
            "exErnIv60d": 39.0,
            "orIvXern20d": 35.5,
            "orFcst20d": 30.0,
            "orIvFcst20d": 31.0,
            "orFcstInf": 34.0,
            "atmIvM1": 38.0,
            "atmFcstIvM1": 30.0,
            "dtExM1": 20,
            "atmIvM2": 42.0,
            "atmFcstIvM2": 33.0,
            "dtExM2": 50,
            "orHv20d": 28.0,
            "clsHv20d": 29.0,
            "ivPctile1m": 65.0,
            "ivPctile1y": 80.0,
            "slopepctile": 75.0,
            "avgOptVolu20d": 450000.0,
            "cOi": 900000,
            "pOi": 850000,
        }
    )
    assert core is not None
    assert core.iv_30d == pytest.approx(0.40)
    assert core.ex_ern_iv_20d == pytest.approx(0.35)
    assert core.ex_ern_iv_60d == pytest.approx(0.39)
    assert core.or_hv_20d == pytest.approx(0.28)
    assert core.or_fcst_20d == pytest.approx(0.30)
    assert core.implied_ern_move == pytest.approx(0.075)
    assert core.abs_avg_ern_move == pytest.approx(0.08)
    assert core.median_abs_past_ern_move == pytest.approx(0.07)
    assert core.past_ern_count == 3
    assert core.next_ern_tod == "amc"
    assert core.next_ern_is_unconfirmed is True
    # Percentiles stay on 0..100, contract volume stays unscaled
    assert core.iv_pctile_1y == pytest.approx(80.0)
    assert core.slope_pctile == pytest.approx(75.0)
    assert core.avg_opt_vol_20d == pytest.approx(450000.0)
    # 30-calendar-day variance-linear interpolation between M1 (20d, 0.30) and M2 (50d, 0.33)
    assert core.fcst_30d_tenor_matched is True
    assert core.fcst_30d_method == "interpolated_m1_m2"
    assert 0.30 < (core.fcst_30d_cal or 0.0) < 0.33
    assert core.parity_implied_spot == pytest.approx(200.0)
    assert not hasattr(core, "spot")


def test_normaliser_does_not_substitute_20d_forecast_when_30d_is_unbracketed():
    core = normalize_core_row(
        {
            "ticker": "AAPL",
            "tradeDate": "2026-11-23",
            "orFcst20d": 18.0,
            "atmFcstIvM1": 20.0,
            "dtExM1": 38,
            "atmFcstIvM2": 22.0,
            "dtExM2": 66,
        }
    )
    assert core is not None
    assert core.fcst_30d_cal is None
    assert core.fcst_30d_tenor_matched is False
    assert core.fcst_30d_method is None


def test_normaliser_keeps_summary_decimals_without_double_dividing():
    summary = normalize_summary_row(
        {
            "ticker": "SPY",
            "tradeDate": "2026-11-23",
            "quoteDate": "2026-11-23T15:00:00Z",
            "iv30d": 0.18,
            "exErnIv20d": 0.17,
            "exErnIv60d": 0.20,
            "exErnDlt25Iv30d": 0.16,
            "exErnDlt75Iv30d": 0.22,
            "impliedEarningsMove": 0.035,
            "stockPrice": 500.0,
        }
    )
    assert summary is not None
    assert summary.iv_30d == pytest.approx(0.18)
    assert summary.implied_earnings_move == pytest.approx(0.035)
    # 25d put-call skew = dlt75 (25d OTM put) - dlt25 (25d OTM call)
    assert summary.put_call_25d_skew == pytest.approx(0.06)
    assert summary.parity_implied_spot == pytest.approx(500.0)


def test_normaliser_put_delta_trap_on_paired_and_single_option_rows():
    # OTM put reported by ORATS with positive call BSM delta = 0.65 -> put delta = -0.35
    assert normalize_option_delta(0.65, "put") == pytest.approx(-0.35)
    assert normalize_option_delta(0.65, "call") == pytest.approx(0.65)
    # Deep ITM put where call delta = 0.0 -> put delta = -1.0
    assert normalize_option_delta(0.0, "put") == pytest.approx(-1.0)
    # Continuous dividend discount: put_delta = call_delta - exp(-q * T)
    expected_div_put = 0.60 - __import__("math").exp(-0.04 * 1.0)
    assert normalize_option_delta(0.60, "put", dte=365, div_yield=0.04) == pytest.approx(expected_div_put)
    # Idempotent if called twice on an already-negative put delta
    assert normalize_option_delta(-0.35, "put") == pytest.approx(-0.35)

    put_leg = normalize_option_row(
        {
            "ticker": "SPY",
            "optionSymbol": "SPY261218P00490000",
            "tradeDate": "2026-11-23",
            "expirDate": "2026-12-18",
            "dte": 25,
            "strike": 490.0,
            "optionType": "Put",
            "bidPrice": 5.0,
            "askPrice": 5.2,
            "optValue": 5.1,
            "smvVol": 0.21,
            "delta": 0.65,
            "gamma": 0.012,
            "theta": -0.15,
            "vega": 0.40,
            "openInterest": 2000,
            "volume": 350,
            "quoteDate": "2026-11-23T15:00:00Z",
        },
        tier=OratsTier.LIVE_OPRA,
    )
    assert put_leg is not None
    assert put_leg.option_type == "put"
    assert put_leg.delta == pytest.approx(-0.35)
    assert put_leg.quote_grade is QuoteGrade.REALTIME
    cq = put_leg.to_contract_quote()
    assert cq.delta == pytest.approx(-0.35)
    assert cq.iv == pytest.approx(0.21)

    paired = normalize_paired_strike_row(
        {
            "ticker": "SPY",
            "tradeDate": "2026-11-23",
            "expirDate": "2026-12-18",
            "dte": 25,
            "strike": 500.0,
            "callBidPrice": 10.0,
            "callAskPrice": 10.2,
            "putBidPrice": 9.8,
            "putAskPrice": 10.0,
            "smvVol": 0.20,
            "delta": 0.52,
            "quoteDate": "2026-11-23T15:00:00Z",
        },
        tier=OratsTier.LIVE_OPRA,
    )
    assert paired is not None
    call_q, put_q = paired
    assert call_q.delta == pytest.approx(0.52)
    assert put_q.delta == pytest.approx(-0.48)


def test_to_vol_inputs_adapter_populates_slice_a_fields():
    core = normalize_core_row(
        {
            "ticker": "MSFT",
            "tradeDate": "2026-11-23",
            "updatedAt": "2026-11-23T21:00:00Z",
            "nextErn": "2027-01-25",
            "nextErnTod": 3,
            "impErnMv": 4.5,
            "absAvgErnMv": 5.0,
            "ernDate1": "2026-10-25",
            "ernMv1": -3.5,
            "ernDate2": "2026-07-25",
            "ernMv2": 5.5,
            "iv30d": 24.0,
            "exErnIv20d": 22.0,
            "exErnIv60d": 25.0,
            "orHv20d": 19.0,
            "atmFcstIvM1": 21.0,
            "dtExM1": 20,
            "atmFcstIvM2": 23.0,
            "dtExM2": 50,
            "ivPctile1y": 68.0,
            "avgOptVolu20d": 120000.0,
        }
    )
    vol = to_vol_inputs(
        core,
        confirmed_next_earn=date(2027, 1, 27),
        confirmed_next_earn_tod="amc",
    )
    assert vol is not None
    assert vol.iv_pct_1y == pytest.approx(68.0)
    assert vol.iv30 == pytest.approx(0.24)
    assert vol.hv20 == pytest.approx(0.19)
    assert vol.implied_earn_move == pytest.approx(0.045)
    assert vol.hist_earn_move == pytest.approx(0.045)
    assert vol.ex_ern_iv20 == pytest.approx(0.22)
    assert vol.ex_ern_iv60 == pytest.approx(0.25)
    assert vol.avg_opt_vol_20d == pytest.approx(120000.0)
    assert vol.next_earn == date(2027, 1, 27)
    assert vol.next_earn_tod == "amc"


# ---------------------------------------------------------------------------
# 2. HTTP safety: query-param token isolation, redaction, and S3 redirects
# ---------------------------------------------------------------------------


def test_http_safety_token_never_leaks_in_errors_logs_or_response_request(world, caplog):
    secret = "synth-super-secret-orats-token"
    cfg = make_cfg(ORATS_API_TOKEN=secret)
    world.orats.tier = "unauthorized"
    http = DataHttpClient(cfg)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(SafeHttpError) as exc_info:
            run(http.get_orats("/datav2/summaries", params={"ticker": "SPY"}))

    err = exc_info.value
    assert err.status_code == 401
    assert err.__cause__ is None
    assert err.__context__ is None
    assert secret not in str(err)
    assert secret not in repr(err)
    assert secret not in caplog.text

    # On 200 OK, attached response.request.url must ALSO be free of token=
    world.orats.tier = "live_opra"
    resp = run(http.get_orats("/datav2/summaries", params={"ticker": "SPY"}))
    assert resp.status_code == 200
    assert secret not in str(resp.request.url)
    # Wire request to FakeOrats DID carry token via params
    orats_reqs = world.net.requests(service="orats")
    assert orats_reqs[-1].params.get("token") == secret


def test_http_safety_blocks_inline_token_disallowed_paths_and_untrusted_redirects(world):
    cfg = make_cfg()
    http = DataHttpClient(cfg)

    for bad_call in (
        lambda: http.get_orats("/datav2/summaries?token=inline"),
        lambda: http.get_orats("/datav2/summaries", params={"ticker": "SPY", "token": "inline"}),
        lambda: http.get_orats("/datav2/summaries", params={"ticker": "SPY", "email": "x@example.invalid"}),
        lambda: http.get_orats("/scanner/scan"),
        lambda: http.get_orats("/backtests/intraday"),
        lambda: http.get_orats("/datav2/hist/one-minute/strikes.csv"),
        lambda: http.get_orats("http://api.orats.io/datav2/summaries"),
        lambda: http.get_orats("https://evil.example/datav2/summaries"),
        lambda: http.post("https://api.orats.io/datav2/summaries", json={}),
    ):
        with pytest.raises(SafeHttpError):
            run(bad_call())

    # Redirect to untrusted host or evil-s3 lookalike is blocked with zero hop
    world.orats.on(
        "GET",
        "/datav2/hist/cores",
        lambda r: httpx.Response(302, headers={"Location": "https://evil-s3.amazonaws.com/steal"}),
    )
    with pytest.raises(SafeHttpError, match="disallowed ORATS redirect"):
        run(http.get_orats("/datav2/hist/cores", params={"ticker": "SPY"}))
    world.assert_no_unexpected_hosts()


def test_http_safety_follows_one_s3_redirect_stripping_token_and_redacting_amz_sig(world):
    cfg = make_cfg(ORATS_API_TOKEN="synth-orats-tok-777")
    http = DataHttpClient(cfg)

    world.orats.s3_blobs["/snapshots/spy_cores.json"] = {"data": [world.orats.core_rows["SPY"]]}
    s3_url = (
        "https://synth-orats.s3.amazonaws.com/snapshots/spy_cores.json"
        "?X-Amz-Credential=" + _FAKE_AKID + "%2F20261124%2Fus-east-1%2Fs3%2Faws4_request"
        "&X-Amz-Signature=synthetics3sig987654"
    )
    world.orats.on(
        "GET",
        "/datav2/hist/cores",
        lambda r: httpx.Response(302, headers={"Location": s3_url}),
    )

    resp = run(http.get_orats("/datav2/hist/cores", params={"ticker": "SPY"}))
    assert resp.status_code == 200
    assert resp.json()["data"][0]["ticker"] == "SPY"
    assert "synthetics3sig987654" not in str(resp.request.url)
    assert "synth-orats-tok-777" not in str(resp.request.url)

    # Verify S3 redaction and non-Bearer header redaction
    scrubbed = scrub_secrets(f"GET {s3_url} Authorization: rawOratsTokenValue123")
    assert "synthetics3sig987654" not in scrubbed
    assert _FAKE_AKID not in scrubbed
    assert "rawOratsTokenValue123" not in scrubbed

    rec = logging.LogRecord("test", logging.WARNING, __file__, 0, "url=%s", (s3_url,), None)
    RedactingLogFilter().filter(rec)
    assert "synthetics3sig987654" not in (rec.args[0] if rec.args else "")


def test_http_safety_enforces_max_bytes_and_forbids_proxy_in_live_mode(world):
    world.orats.on("GET", "/datav2/summaries", lambda r: json_response({"blob": "x" * 4096}))
    http = DataHttpClient(make_cfg())
    with pytest.raises(SafeHttpError, match="bytes"):
        run(http.get_orats("/datav2/summaries", params={"ticker": "SPY"}, max_bytes=512))

    live_proxy_cfg = make_cfg(MODE="LIVE", STOCK_AGENT_CREDENTIAL_PROXY=True)
    with pytest.raises(SafeHttpError, match="forbidden when MODE=LIVE"):
        run(DataHttpClient(live_proxy_cfg).get_orats("/datav2/summaries", params={"ticker": "SPY"}))


# ---------------------------------------------------------------------------
# 3. Feature flag, startup tier probe & latch, health rows, and budget
# ---------------------------------------------------------------------------


def test_disabled_flag_makes_zero_calls_and_leaves_equity_gate_green(world):
    cfg = make_cfg(ORATS_ENABLED=False)
    health = ProviderHealthRegistry(cfg, now=world.clock.now)
    now = world.clock.now()
    health.record_broker_ok(at=now)
    health.record_llm_ok("openai", at=now)
    health.record_quote("SPY", now, source="alpaca")
    health.record_news_poll(["SPY"], now, source="alpaca")

    client = OratsClient(cfg, health=health, now=world.clock.now)
    tier = run(client.probe_and_latch_tier())
    assert tier is OratsTier.UNAVAILABLE
    env = run(client.get_summaries(["SPY"]))
    assert env.label is StalenessLabel.ABSENT
    assert world.net.requests(service="orats") == []
    assert health.status("orats", "quotes_greeks").state is HealthState.DISABLED  # type: ignore[union-attr]
    assert health.research_entry_blockers("SPY") == ()


@pytest.mark.parametrize(
    ("fake_tier", "expected_tier", "expected_monthly_cap", "expected_daily_cap", "expected_qg_state"),
    [
        ("live_opra", OratsTier.LIVE_OPRA, 100_000, 3_800, HealthState.HEALTHY),
        ("live_derived", OratsTier.LIVE_DERIVED, 100_000, 3_800, HealthState.DEGRADED),
        ("delayed", OratsTier.DELAYED, 20_000, 750, HealthState.HEALTHY),
        ("unauthorized", OratsTier.UNAVAILABLE, 0, 0, HealthState.UNHEALTHY),
    ],
)
def test_tier_probe_latches_and_adapts_budget_and_health(
    world,
    tmp_path,
    fake_tier,
    expected_tier,
    expected_monthly_cap,
    expected_daily_cap,
    expected_qg_state,
):
    world.orats.tier = fake_tier
    store = StateStore(tmp_path / "state.db")
    store.open()
    try:
        cfg = make_cfg()
        health = ProviderHealthRegistry(cfg, store=store, now=world.clock.now)
        client = OratsClient(cfg, health=health, store=store, now=world.clock.now)

        detected = run(client.probe_and_latch_tier())
        assert detected is expected_tier
        assert client.budget.spec.monthly_cap == expected_monthly_cap
        assert client.budget.spec.daily_cap == expected_daily_cap
        assert health.status("orats", "tier").tier == expected_tier.value  # type: ignore[union-attr]
        assert health.status("orats", "quotes_greeks").state is expected_qg_state  # type: ignore[union-attr]

        # Restarted client hydrates latched tier from StateStore without extra probe HTTP calls
        calls_before = len(world.net.requests(service="orats"))
        client2 = OratsClient(cfg, health=health, store=store, now=world.clock.now)
        assert run(client2.probe_and_latch_tier()) is expected_tier
        assert len(world.net.requests(service="orats")) == calls_before
    finally:
        store.close()


def test_request_budget_ringfences_p0_exits_and_p1_orders_when_scans_exhausted(world, tmp_path):
    world.orats.tier = "delayed"  # 750/day cap -> P3=487, P2=600, P1=675, P0=750
    store = StateStore(tmp_path / "state.db")
    store.open()
    try:
        client = OratsClient(make_cfg(), store=store, now=world.clock.now)
        assert run(client.probe_and_latch_tier()) is OratsTier.DELAYED

        # Advance usage to 600 calls (80% of 750): P3 and P2 blocked, P1 and P0 still allowed
        client.budget.reserve(600, priority=BudgetPriority.P2_SCAN)
        with pytest.raises(OratsBudgetExhausted):
            client.budget.reserve(1, priority=BudgetPriority.P3_BACKFILL)
        with pytest.raises(OratsBudgetExhausted):
            client.budget.reserve(1, priority=BudgetPriority.P2_SCAN)

        # P1 order quote still succeeds up to 90% (675)
        client.budget.reserve(75, priority=BudgetPriority.P1_ORDER)
        with pytest.raises(OratsBudgetExhausted):
            client.budget.reserve(1, priority=BudgetPriority.P1_ORDER)

        # P0 held-position exit quote still succeeds up to 100% (750)
        env = run(
            client.get_option_quotes(
                ["SPY261218P00500000"],
                priority=BudgetPriority.P0_CRITICAL,
                bypass_cache=True,
            )
        )
        assert "SPY261218P00500000" in env.data
        assert env.data["SPY261218P00500000"].delta == pytest.approx(-0.48)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Batching, caching, staleness transitions, 2,000-row cap, and EOD history
# ---------------------------------------------------------------------------


def test_multi_symbol_chunking_caching_staleness_and_immutable_eod_cache(world, tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.open()
    try:
        syms = [f"S{i:02d}" for i in range(23)]
        for s in syms:
            world.orats.seed_synthetic_symbol(s, spot=100.0)

        client = OratsClient(make_cfg(), store=store, now=world.clock.now)
        run(client.probe_and_latch_tier())

        # 23 symbols -> 3 chunked calls of <=10 symbols on /datav2/cores
        cores_env = run(client.get_cores(syms))
        assert len(cores_env.data) == 23
        assert cores_env.label is StalenessLabel.FRESH
        core_reqs = world.net.requests(service="orats", path="/datav2/cores")
        assert len(core_reqs) == 3

        # Cached hit within TTL issues zero new requests and ages across SimClock
        world.clock.advance(seconds=1_200)
        cached_env = run(client.get_cores(syms))
        assert len(world.net.requests(service="orats", path="/datav2/cores")) == 3
        assert cached_env.age_sec == pytest.approx(1_200.0)

        # Verify staleness classifier transitions cleanly across bands
        t0 = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)
        assert classify_staleness("live_quotes", t0, t0 + timedelta(seconds=10))[0] is StalenessLabel.FRESH
        assert classify_staleness("live_quotes", t0, t0 + timedelta(seconds=30))[0] is StalenessLabel.WARM
        assert classify_staleness("live_quotes", t0, t0 + timedelta(seconds=90))[0] is StalenessLabel.STALE
        assert classify_staleness("live_quotes", t0, t0 + timedelta(seconds=125))[0] is StalenessLabel.DEAD
        assert classify_staleness("live_quotes", None, t0)[0] is StalenessLabel.DEAD
        assert classify_staleness("live_quotes", t0 + timedelta(seconds=30), t0)[0] is StalenessLabel.DEAD

        # Immutable EOD history cached in SQLite across restarts
        past_day = date(2026, 11, 10)
        hist1 = run(client.get_eod_history("cores", ["S00", "S01"], trade_date=past_day))
        assert set(hist1.data.keys()) == {"S00", "S01"}
        hist_calls = len(world.net.requests(service="orats", path="/datav2/hist/cores"))
        assert hist_calls == 1

        client_restarted = OratsClient(make_cfg(), store=store, now=world.clock.now)
        hist2 = run(client_restarted.get_eod_history("cores", ["S00", "S01"], trade_date=past_day))
        assert hist2.source == "orats_hist_cache"
        assert set(hist2.data.keys()) == {"S00", "S01"}
        assert len(world.net.requests(service="orats", path="/datav2/hist/cores")) == 1
    finally:
        store.close()


def test_chain_strikes_enforces_deterministic_2000_row_cap(world):
    ts = world.orats._ts_iso()
    # 1,200 paired strikes -> 2,400 option contracts -> deterministically capped to 2,000 closest to spot/target_dte
    world.orats.strike_rows["QQQ"] = [
        {
            "ticker": "QQQ",
            "tradeDate": "2026-11-23",
            "expirDate": "2026-12-26",
            "dte": 33,
            "strike": float(100 + i),
            "stockPrice": 500.0,
            "callBidPrice": 2.0,
            "callAskPrice": 2.2,
            "putBidPrice": 2.0,
            "putAskPrice": 2.2,
            "smvVol": 0.22,
            "delta": 0.50,
            "quoteDate": ts,
            "updatedAt": ts,
        }
        for i in range(1_200)
    ]
    client = OratsClient(make_cfg(), now=world.clock.now)
    env = run(client.get_chain_strikes("QQQ", target_dte=35, spot_hint=500.0))
    assert env.truncated is True
    assert len(env.data) == MAX_PROVIDER_ROWS
    # ATM 500 strike contracts are guaranteed retained while far-away tail strikes are dropped
    assert "QQQ261226C00500000" in env.data
    assert "QQQ261226P00500000" in env.data
    assert env.data["QQQ261226P00500000"].delta == pytest.approx(-0.50)


# ---------------------------------------------------------------------------
# 5. Quote-grade resolution (R2) and Alpaca + ORATS chain merging
# ---------------------------------------------------------------------------


def test_r2_quote_grade_resolution_matrix_and_weakest_leg_rule():
    assert weakest([QuoteGrade.REALTIME, QuoteGrade.DELAYED]) is QuoteGrade.DELAYED
    assert weakest([QuoteGrade.REALTIME, QuoteGrade.INDICATIVE]) is QuoteGrade.INDICATIVE
    assert weakest([QuoteGrade.REALTIME, QuoteGrade.UNAVAILABLE]) is QuoteGrade.UNAVAILABLE
    assert weakest([]) is QuoteGrade.UNAVAILABLE

    # 1. Paper + free indicative + debit family (needs_greeks=False) -> probation 1-lot allowed with label
    d1 = resolve_quote_grade(
        mode="paper",
        alpaca_opra_entitled=False,
        alpaca_indicative_available=True,
        orats_tier=OratsTier.UNAVAILABLE,
        needs_greeks=False,
    )
    assert d1.grade is QuoteGrade.INDICATIVE
    assert d1.may_open is True
    assert d1.probation_size_only is True
    assert d1.may_promote_above_probation is False
    assert d1.card_label == "delayed quotes"

    # 2. Paper + indicative + credit/condor (needs_greeks=True) without ORATS -> blocked (no local BS fallback)
    d2 = resolve_quote_grade(
        mode="paper",
        alpaca_opra_entitled=False,
        alpaca_indicative_available=True,
        orats_tier=OratsTier.UNAVAILABLE,
        needs_greeks=True,
    )
    assert d2.may_open is False
    assert d2.reason == "needs_orats_greeks"

    # 3. Paper + indicative + credit/condor + ORATS LIVE_DERIVED greeks -> probation open allowed!
    d3 = resolve_quote_grade(
        mode="paper",
        alpaca_opra_entitled=False,
        alpaca_indicative_available=True,
        orats_tier=OratsTier.LIVE_DERIVED,
        needs_greeks=True,
    )
    assert d3.grade is QuoteGrade.INDICATIVE
    assert d3.has_orats_greeks is True
    assert d3.may_open is True
    assert d3.probation_size_only is True
    assert d3.card_label == "delayed quotes"

    # 4. Paper + ORATS LIVE_OPRA -> REALTIME, eligible for promoted sizing, no delayed label
    d4 = resolve_quote_grade(
        mode="paper",
        alpaca_opra_entitled=False,
        orats_tier=OratsTier.LIVE_OPRA,
        needs_greeks=True,
    )
    assert d4.grade is QuoteGrade.REALTIME
    assert d4.quote_source == "orats_live"
    assert d4.may_open is True
    assert d4.probation_size_only is False
    assert d4.may_promote_above_probation is True
    assert d4.card_label is None

    # 5. Live money (any non-paper mode) -> hard-coded REALTIME requirement
    for non_paper in ("live", "LIVE", "production"):
        blocked = resolve_quote_grade(
            mode=non_paper,
            alpaca_opra_entitled=False,
            alpaca_indicative_available=True,
            orats_tier=OratsTier.DELAYED,
            needs_greeks=False,
        )
        assert blocked.may_open is False
        assert blocked.reason == "live_requires_realtime"

        allowed = resolve_quote_grade(
            mode=non_paper,
            alpaca_opra_entitled=True,
            orats_tier=OratsTier.DELAYED,
            needs_greeks=True,
        )
        assert allowed.grade is QuoteGrade.REALTIME
        assert allowed.may_open is True


def test_alpaca_opra_probe_and_chain_quote_merging(world, tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.open()
    try:
        cfg = make_cfg()
        http = DataHttpClient(cfg)

        # Simulate Alpaca returning 403 OPRA agreement not signed when feed=opra
        world.alpaca.fail(
            "/v1beta1/options/snapshots*",
            "status",
            status=403,
            body={"message": "OPRA agreement is not signed"},
        )
        assert run(probe_alpaca_opra_entitlement(http, store=store, now=world.clock.now)) is False

        # Merge Alpaca indicative quote (no greeks/IV) with ORATS LIVE_DERIVED greeks/IV
        world.orats.tier = "live_derived"
        client = OratsClient(cfg, http=http, store=store, now=world.clock.now)
        orats_env = run(client.get_option_quotes(["SPY261218P00500000"]))
        put_oq = orats_env.data["SPY261218P00500000"]
        assert put_oq.bid is None
        assert put_oq.delta == pytest.approx(-0.48)

        merged = merge_quotes_for_chain(
            {
                "SPY261218P00500000": {
                    "latestQuote": {"bp": 9.75, "ap": 10.05, "t": "2026-11-23T14:30:00Z"},
                }
            },
            orats_env.data,
            alpaca_opra_entitled=False,
            orats_tier=OratsTier.LIVE_DERIVED,
        )
        cq = merged["SPY261218P00500000"]
        assert cq.bid == pytest.approx(9.75)
        assert cq.ask == pytest.approx(10.05)
        assert cq.delta == pytest.approx(-0.48)
        assert cq.iv == pytest.approx(0.20)
    finally:
        store.close()


def test_remaining_endpoints_ivrank_monies_wham_earnings_and_vol_inputs_bundle(world):
    ts = world.orats._ts_iso()
    world.orats.wham_rows["SPY"] = {
        "ticker": "SPY",
        "tradeDate": "2026-11-23",
        "quoteDate": ts,
        "updatedAt": ts,
        "iv": 0.20,
        "ivExMacro": 0.18,
        "macroShare10d": 0.25,
        "contango10d": 0.10,
        "hv": 0.15,
        "eventDays": [{"date": "2026-12-09", "event": "FOMC"}],
    }
    world.orats.monies_implied_rows["SPY"] = [
        {
            "ticker": "SPY",
            "tradeDate": "2026-11-23",
            "expirDate": "2026-12-18",
            "updatedAt": ts,
            "stockPrice": 500.0,
            "atmiv": 0.20,
            "slope": -0.12,
            "deriv": 0.04,
            "vol50": 0.20,
            "vol25": 0.18,
            "vol75": 0.23,
        }
    ]
    world.orats.monies_forecast_rows["SPY"] = [
        {
            "ticker": "SPY",
            "tradeDate": "2026-11-23",
            "expirDate": "2026-12-18",
            "updatedAt": ts,
            "stockPrice": 500.0,
            "vol50": 0.17,
            "vol25": 0.16,
            "vol75": 0.20,
        }
    ]
    world.orats.earnings_rows["SPY"] = [
        {"ticker": "SPY", "earnDate": "2026-10-25", "anncTod": "1630", "updatedAt": ts},
        {"ticker": "SPY", "earnDate": "2026-07-25", "anncTod": "1100", "updatedAt": ts},
    ]

    client = OratsClient(make_cfg(), now=world.clock.now)
    run(client.probe_and_latch_tier())

    ivr = run(client.get_ivrank(["SPY"]))
    assert ivr.data["SPY"].iv == pytest.approx(0.20)
    assert ivr.data["SPY"].iv_pct_1y == pytest.approx(60.0)

    wham = run(client.get_wham(["SPY"]))
    assert wham.data["SPY"].iv == pytest.approx(0.20)
    assert wham.data["SPY"].iv_ex_macro == pytest.approx(0.18)
    assert wham.data["SPY"].macro_share_10d == pytest.approx(0.25)
    assert wham.data["SPY"].event_days[0]["event"] == "FOMC"

    ms = run(client.get_monies_surface(["SPY"]))
    assert ms.data["SPY"][0].atm_iv == pytest.approx(0.20)
    assert ms.data["SPY"][0].forecast_atm_vol == pytest.approx(0.17)
    assert ms.data["SPY"][0].vol25 == pytest.approx(0.18)
    assert ms.data["SPY"][0].vol75 == pytest.approx(0.23)

    eh = run(client.get_earnings_history("SPY"))
    assert len(eh.data) == 2
    assert eh.data[0].earn_date == date(2026, 10, 25)
    assert eh.data[0].annc_tod == "amc"
    assert eh.data[1].earn_date == date(2026, 7, 25)
    assert eh.data[1].annc_tod == "bmo"

    # Unconfirmed ORATS nextErn is NOT surfaced as confirmed next_earn by default
    bundle_unconfirmed = run(client.get_vol_inputs_bundle(["SPY"]))
    v_unconfirmed = bundle_unconfirmed.data["SPY"]
    assert v_unconfirmed.iv30 == pytest.approx(0.20)
    assert v_unconfirmed.iv_pct_1y == pytest.approx(60.0)
    assert v_unconfirmed.next_earn is None

    # Confirmed Finnhub/issuer date IS surfaced cleanly
    bundle_confirmed = run(
        client.get_vol_inputs_bundle(
            ["SPY"],
            confirmed_earnings={"SPY": (date(2027, 1, 28), "amc")},
        )
    )
    assert bundle_confirmed.data["SPY"].next_earn == date(2027, 1, 28)
    assert bundle_confirmed.data["SPY"].next_earn_tod == "amc"


def test_enabled_flag_with_missing_token_latches_missing_key_once_and_preserves_equity(world, caplog):
    cfg = make_cfg(ORATS_ENABLED=True, ORATS_API_TOKEN="")
    transitions: list[tuple[str, str, HealthState, HealthState]] = []
    health = ProviderHealthRegistry(
        cfg,
        now=world.clock.now,
        on_transition=lambda updated, prev: transitions.append(
            (updated.provider, updated.capability, prev, updated.state)
        ),
    )
    # Must seed UNKNOWN (never silently DISABLED) when ORATS_ENABLED=True and token is blank
    assert health.status("orats", "options_data").state is HealthState.UNKNOWN  # type: ignore[union-attr]
    assert health.status("orats", "quotes_greeks").state is HealthState.UNKNOWN  # type: ignore[union-attr]

    now = world.clock.now()
    health.record_broker_ok(at=now)
    health.record_llm_ok("perplexity", at=now)
    health.record_quote("SPY", now, source="alpaca")
    health.record_news_poll(["SPY"], now, source="alpaca")

    client = OratsClient(cfg, health=health, now=world.clock.now)
    assert client.flag_enabled is True
    assert client.enabled is False

    with caplog.at_level(logging.WARNING, logger="stock_agent.orats_client"):
        assert run(client.probe_and_latch_tier()) is OratsTier.UNAVAILABLE
        # Subsequent generic key-probe + runtime calls emit zero extra warnings or transitions
        health.probe_options_provider_keys(at=now)
        assert run(client.probe_and_latch_tier()) is OratsTier.UNAVAILABLE
        assert run(client.get_summaries(["SPY"])).label is StalenessLabel.ABSENT

    assert world.net.requests(service="orats") == []
    orats_transitions = [t for t in transitions if t[0] == "orats"]
    assert len(orats_transitions) == 1
    assert orats_transitions[0] == ("orats", "options_data", HealthState.UNKNOWN, HealthState.ABSENT)
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1

    assert health.status("orats", "options_data").latched_reason == "missing_key"  # type: ignore[union-attr]
    assert health.status("orats", "quotes_greeks").state is HealthState.ABSENT  # type: ignore[union-attr]
    assert health.status("orats", "quotes_greeks").latched_reason == "missing_key"  # type: ignore[union-attr]
    assert health.status("orats", "tier").tier == "unavailable"  # type: ignore[union-attr]
    assert health.is_options_signal_available("orats", now=now) is False
    assert health.research_entry_blockers("SPY", now=now) == ()


def test_rejected_key_startup_and_concurrent_runtime_converge_to_single_warning_and_transition(
    world,
    tmp_path,
    caplog,
):
    # Case A: Startup 401 rejection -> 1 HTTP call, 1 ORATS transition, 1 warning, 0 subsequent calls
    world.orats.tier = "unauthorized"
    store = StateStore(tmp_path / "rej.db")
    store.open()
    try:
        cfg = make_cfg()
        transitions: list[tuple[str, str, HealthState, HealthState]] = []
        health = ProviderHealthRegistry(
            cfg,
            store=store,
            now=world.clock.now,
            on_transition=lambda updated, prev: transitions.append(
                (updated.provider, updated.capability, prev, updated.state)
            ),
        )
        client = OratsClient(cfg, health=health, store=store, now=world.clock.now)
        with caplog.at_level(logging.WARNING, logger="stock_agent.orats_client"):
            assert run(client.probe_and_latch_tier()) is OratsTier.UNAVAILABLE
            calls_after_probe = len(world.net.requests(service="orats"))
            assert calls_after_probe == 1
            assert run(client.get_summaries(["SPY"])).label is StalenessLabel.ABSENT
            assert run(client.get_vol_inputs_bundle(["SPY"])).label is StalenessLabel.ABSENT
            assert len(world.net.requests(service="orats")) == calls_after_probe

        orats_transitions = [t for t in transitions if t[0] == "orats"]
        assert len(orats_transitions) == 1
        assert orats_transitions[0] == ("orats", "options_data", HealthState.UNKNOWN, HealthState.PLAN_BLOCKED)
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
        assert health.status("orats", "options_data").latched_reason == "rejected_key"  # type: ignore[union-attr]
        assert health.status("orats", "quotes_greeks").state is HealthState.UNHEALTHY  # type: ignore[union-attr]
        assert health.is_options_signal_available("orats") is False
    finally:
        store.close()

    # Case B: Healthy DELAYED startup (steps 1 & 2 get 403 silently) -> mid-session concurrent 401 revocation
    caplog.clear()
    world.orats.tier = "delayed"
    transitions2: list[tuple[str, str, HealthState, HealthState]] = []
    cfg2 = make_cfg()
    health2 = ProviderHealthRegistry(
        cfg2,
        now=world.clock.now,
        on_transition=lambda updated, prev: transitions2.append(
            (updated.provider, updated.capability, prev, updated.state)
        ),
    )
    client2 = OratsClient(cfg2, health=health2, now=world.clock.now)
    with caplog.at_level(logging.WARNING, logger="stock_agent.orats_client"):
        assert run(client2.probe_and_latch_tier()) is OratsTier.DELAYED
        # DELAYED startup must emit only 1 UNKNOWN -> HEALTHY transition and 0 warnings
        assert [t for t in transitions2 if t[0] == "orats"] == [
            ("orats", "options_data", HealthState.UNKNOWN, HealthState.HEALTHY)
        ]
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

        # Revoke token mid-session before concurrent 3-endpoint bundle fetch (cores + summaries + ivrank)
        world.orats.tier = "unauthorized"
        with pytest.raises(SafeHttpError):
            run(client2.get_vol_inputs_bundle(["SPY"]))

        calls_after_revocation = len(world.net.requests(service="orats"))
        assert client2.latched_tier is OratsTier.UNAVAILABLE
        # Subsequent desk_vol_hook / fetches short-circuit with 0 HTTP calls and 0 new warnings
        assert run(client2.get_summaries(["SPY"])).label is StalenessLabel.ABSENT
        assert len(world.net.requests(service="orats")) == calls_after_revocation

    orats_transitions2 = [t for t in transitions2 if t[0] == "orats"]
    assert orats_transitions2 == [
        ("orats", "options_data", HealthState.UNKNOWN, HealthState.HEALTHY),
        ("orats", "options_data", HealthState.HEALTHY, HealthState.PLAN_BLOCKED),
    ]
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1


