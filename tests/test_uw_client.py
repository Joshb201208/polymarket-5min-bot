"""Hand-written synthetic protocol tests. No captured vendor rows or network."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from stock_agent.uw_client import QuotaClass, UnusualWhalesClient, UWError

NOW = datetime(2030, 1, 8, 16, tzinfo=UTC)


def flow(**changes):
    return {
        "ticker": "ZZZ", "created_at": "2030-01-08T15:59:00Z",
        "option_chain": "ZZZ300215C00100000", "total_premium": "120000",
        "total_ask_side_prem": "96000", "total_bid_side_prem": "12000",
        "has_multileg": False, "all_opening_trades": False, "alert_rule": "untrusted test words",
        **changes,
    }


def run(handler, scenario, **settings):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            adapter = UnusualWhalesClient(http=http, api_key="fixture-only", enabled=True,
                                          clock=lambda: NOW, **settings)
            await scenario(adapter)

    asyncio.run(go())


def test_probe_latches_inferred_quota_and_flow_normalizes_without_text():
    calls = []

    def handler(req):
        calls.append(req)
        headers = {"x-uw-token-req-limit": "25000", "x-uw-daily-req-count": "3",
                   "x-uw-req-per-minute-remaining": "0"}
        rows = []
        if req.url.path == "/api/option-trades/flow-alerts" and req.url.params["limit"] != "1":
            rows = [flow(), flow(alert_rule="duplicate"), flow(ticker="broken /")]
        return httpx.Response(200, json={"data": rows}, headers=headers)

    async def scenario(adapter):
        health = await adapter.probe()
        assert health.quota_class is QuotaClass.STARTER_LIKE
        assert health.quota_limit == 25000 and health.quota_used == 3
        assert (await adapter.probe()) == health
        (row,) = await adapter.flow_alerts(("ZZZ",), since=NOW - timedelta(minutes=5))
        assert row.symbol == "ZZZ" and row.observed_at.tzinfo is UTC
        assert row.premium == Decimal(120000) and row.ask_premium == Decimal(96000)
        assert row.occ == "ZZZ300215C00100000" and row.opening_proxy is False
        assert "untrusted" not in repr(row)
        assert len(calls) == 2
        assert all(r.method == "GET" and r.url.host == "api.unusualwhales.com" for r in calls)
        assert calls[1].url.params["ticker_symbol"] == "ZZZ"
        assert calls[1].headers["authorization"] == "Bearer fixture-only"
        assert "fixture-only" not in repr(adapter)
        for _ in range(4):
            await adapter.market_tide(NOW.date())
        with pytest.raises(UWError, match="local_budget"):
            await adapter.market_tide(NOW.date())
        assert len(calls) == 6

    run(handler, scenario)


@pytest.mark.parametrize(("path", "row", "method"), [
    ("/api/stock/ZZZ/net-prem-ticks",
     {"tape_time": "2030-01-08T15:58:00Z", "net_call_premium": "-20", "net_put_premium": "30"},
     "net_premium"),
    ("/api/market/market-tide",
     {"timestamp": "2030-01-08T15:58:00Z", "net_call_premium": "-20", "net_put_premium": "30"},
     "market_tide"),
    ("/api/stock/ZZZ/greek-exposure",
     {"date": "2030-01-08T00:00:00Z", "call_gamma": "20", "put_gamma": "-30"},
     "greek_exposure"),
    ("/api/darkpool/ZZZ",
     {"tracking_id": 17, "ticker": "ZZZ", "executed_at": "2030-01-08T15:55:00Z",
      "trf_executed_at": "2030-01-08T15:57:00Z", "price": "100", "size": 1000,
      "premium": "100000", "canceled": False},
     "dark_pool"),
])
def test_positioning_endpoints_typed_and_read_only(path, row, method):
    def handler(req):
        assert req.method == "GET" and req.url.path == path
        assert req.url.params["date"] == "2030-01-08"
        rows = [row, row]
        if method == "dark_pool":
            rows += [dict(row, tracking_id=18, canceled=True)]
        return httpx.Response(200, json={"data": rows})

    async def scenario(adapter):
        fn = getattr(adapter, method)
        (observed,) = await (fn(date(2030, 1, 8)) if method == "market_tide" else fn("ZZZ", date(2030, 1, 8)))
        if method in {"market_tide", "net_premium"}:
            assert (observed.net_call, observed.net_put) == (Decimal(-20), Decimal(30))
            assert observed.incremental is (True if method == "net_premium" else None)
        elif method == "greek_exposure":
            assert observed.session == NOW.date() and observed.put_gamma == Decimal(-30)
        else:
            assert observed.reported_at > observed.executed_at

    run(handler, scenario)


def test_uncapped_headers_do_not_claim_subscription_name():
    async def scenario(adapter):
        h = await adapter.probe()
        assert h.quota_class is QuotaClass.NO_QUOTA_HEADER
        assert h.quota_limit is None and h.max_requests_per_session == 350

    run(lambda _: httpx.Response(200, json={"data": []}), scenario)


@pytest.mark.parametrize(("status", "code", "label"), [
    (401, "wrong", "unauthorized"), (403, "wrong", "plan_blocked"),
    (429, "daily_request_limit_hit", "provider_quota"),
    (429, "concurrent_limit_exceeded", "provider_busy"),
    (302, "wrong", "redirect_denied"),
])
def test_errors_are_safe_and_latch(status, code, label):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(status, json={"code": code, "comment": "never echo test payload"},
                              headers={"Location": "https://invalid.example/", "Retry-After": "20"})

    async def scenario(adapter):
        for _ in range(2):
            with pytest.raises(UWError, match=f"^{label}$") as err:
                await adapter.market_tide(NOW.date())
            assert "never echo" not in str(err.value)
        assert len(calls) == 1

    run(handler, scenario)


def test_cross_client_concurrency_and_invalid_ticker():
    async def go():
        in_flight = high_water = 0

        async def handler(req):
            nonlocal in_flight, high_water
            assert req.url.host == "api.unusualwhales.com"
            in_flight += 1
            high_water = max(high_water, in_flight)
            await asyncio.sleep(0)
            in_flight -= 1
            return httpx.Response(200, json={"data": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            a, b = [UnusualWhalesClient(http=http, api_key="fixture-only", enabled=True) for _ in range(2)]
            await asyncio.gather(a.market_tide(NOW.date()), b.market_tide(NOW.date()))
            assert high_water == 1
            with pytest.raises(ValueError, match="ticker"):
                await a.net_premium("../portfolio", NOW.date())

    asyncio.run(go())


def test_missing_key_or_off_never_calls_transport():
    async def go():
        async def no_calls(req):
            raise AssertionError("unavailable adapter sent a request")

        async with httpx.AsyncClient(transport=httpx.MockTransport(no_calls)) as http:
            for key, flag, expected in [("", True, "missing_key"), ("fixture-only", False, "disabled")]:
                adapter = UnusualWhalesClient(http=http, api_key=key, enabled=flag)
                assert (await adapter.probe()).status == expected
                with pytest.raises(UWError, match=expected):
                    await adapter.market_tide(NOW.date())

    asyncio.run(go())


def test_bad_success_shape_or_nonfinite_numbers_are_not_healthy_empty():
    async def scenario(adapter):
        with pytest.raises(UWError, match="malformed"):
            await adapter.flow_alerts(("ZZZ",), since=NOW - timedelta(minutes=5))

    run(lambda _: httpx.Response(200, json={"data": [flow(total_premium="NaN")]}), scenario)
