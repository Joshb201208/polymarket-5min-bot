"""Phase B (3 Dec 2026) Gateway behaviours: requests that never answer, and a gateway
clock that drifts mid-session. Synthetic ids and round numbers only.

a. a second reqAccountUpdates for the connect-time subscription never ends;
b. reqCompletedOrders gets no answer (error 321);
d. a broad reqContractDetails never answers and must not starve later requests;
plus a stale account stream and a gateway clock offset.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import contracts as contracts_mod
from stock_agent.ibkr.options_data import IbkrOptionsData
from tests.ibkr_mini_fake import AccountValue
from tests.test_ibkr_equity import LIVE, _gateway_marker, make, req, run  # noqa: F401 - fixture

CASH = [AccountValue(LIVE, "NetLiquidation", "10000", "USD"),
        AccountValue(LIVE, "TotalCashValue", "10000", "USD"),
        AccountValue(LIVE, "AccountReady", "true", "")]


def _client(**kw):
    ib, c = make(**kw)
    ib.values = list(CASH)
    seen: list = []

    def mapper(rows, *, at, usd_ledger_cash=None):
        seen.append(({(v.tag, v.currency): v.value for v in rows}, at))
        return "ACCOUNT"

    c._account_mapper = mapper
    return ib, c, seen


# ------------------------------------------------------------------ a. account view


def test_connect_and_get_account_never_resubscribe_to_account_updates():
    async def go():
        ib, c, seen = _client()
        assert await c.connect()                       # resync must not hang on a re-subscribe
        assert await c.get_account() == "ACCOUNT"
        assert ib.account_requests == 0
        assert seen[-1][0][("TotalCashValue", "USD")] == "10000"
        await c.aclose()
    run(asyncio.wait_for(go(), 10))


def test_unanswered_summary_leaves_the_account_view_unknown_not_stale():
    async def go():
        ib, c, _ = _client()
        ib.values.append(AccountValue(LIVE, "AccruedCash", "5", "USD"))
        await c.connect()
        await c.get_account()
        assert str(c.accrued_usd()["AccruedCash"]) == "5"
        ib.summary_answers = False
        with pytest.raises(BrokerError):
            await c.get_account()
        assert c._account_rows == [] and c.accrued_usd()["AccruedCash"] is None
        await c.aclose()
    run(go())


def test_every_summary_request_is_cancelled():
    async def go():
        ib, c, _ = _client()
        await c.connect()
        for _ in range(3):
            await c.get_account()
        ib.summary_answers = False
        with pytest.raises(BrokerError):
            await c.get_account()
        assert ib.active_summaries == set()            # IBKR allows two live summaries
        await c.aclose()
    run(go())


def test_fresh_summary_overrides_the_stream_and_a_stale_stream_pauses_entries_only():
    async def go():
        ib, c, seen = _client()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        await c.connect()
        ib.summary_values = [AccountValue(LIVE, "NetLiquidation", "9000", "USD"),
                             AccountValue(LIVE, "TotalCashValue", "9000", "USD")]
        await c.get_account()                          # stream still says 10000: normal lag
        assert seen[-1][0][("TotalCashValue", "USD")] == "9000"
        assert c.session.entry_blocks == {}
        ib.now += timedelta(seconds=240)
        await c.get_account()                          # still disagreeing: stream is stale
        assert "account_stream" in c.session.entry_blocks
        assert [a[3] for a in alerts] == ["ibkr:account_stream"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        assert ib.placed == []
        ib.values[1] = AccountValue(LIVE, "TotalCashValue", "9000", "USD")
        await c.get_account()                          # stream caught up: entries resume
        assert c.session.entry_blocks == {}
        await c.submit_order(req())
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ b. completed orders


def test_unanswered_completed_orders_keep_a_miss_uncertain_and_retry_at_most_once_a_minute():
    async def go():
        ib, c, _ = _client()
        ib.completed_answers = False
        t0 = time.monotonic()
        assert await c.connect()                       # resync finishes without completed orders
        assert time.monotonic() - t0 < 5
        with pytest.raises(BrokerError) as e:
            await c.get_order("123456")
        assert e.value.uncertain and e.value.kind != "not_found"
        t1 = time.monotonic()
        with pytest.raises(BrokerError) as e:          # inside the minute: no second wait
            await c.get_order("123456")
        assert e.value.uncertain and time.monotonic() - t1 < 0.5
        ib.completed_answers = True
        ib.now += timedelta(seconds=61)
        with pytest.raises(BrokerError) as e:          # known now: a miss is a real miss
            await c.get_order("123456")
        assert e.value.kind == "not_found"
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ gateway clock


def test_gateway_clock_offset_pauses_entries_alerts_once_and_clears():
    async def go():
        ib, c, seen = _client()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        await c.connect()
        await c.get_account()
        assert c.session.entry_blocks == {} and seen[-1][1] == ib.now
        ib.gateway_clock_offset = timedelta(seconds=1031)
        await c.get_account()
        await c.get_account()
        assert c.clock_skew_s == pytest.approx(1031)
        assert seen[-1][1] == ib.now                   # local clock, never the drifted gateway
        assert [a[3] for a in alerts] == ["ibkr:clock_skew"]
        with pytest.raises(BrokerError, match="paused"):
            await c.submit_order(req())
        assert ib.placed == []
        ib.gateway_clock_offset = timedelta(seconds=-2)  # whole-second rounding: fine
        await c.get_account()
        assert c.session.entry_blocks == {}
        await c.submit_order(req())
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_gateway_clock_offset_never_blocks_a_risk_reducing_write():
    async def go():
        ib, c, _ = _client()
        await c.connect()
        ib.gateway_clock_offset = timedelta(seconds=-600)
        await c.get_account()
        assert "clock_skew" in c.session.entry_blocks
        gen = c.session.require_write("cancel", risk_reducing=True)
        assert gen == c.session.connection_generation
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ d. contract details


class _HangingIB:
    """Answers every symbol except those in `hang`, which never answer."""

    def __init__(self, hang):
        self.hang = set(hang)

    async def _maybe_hang(self, symbol):
        if symbol in self.hang:
            await asyncio.get_running_loop().create_future()

    async def reqContractDetailsAsync(self, contract):
        await self._maybe_hang(contract.symbol)
        c = SimpleNamespace(conId=1000, secType="STK", currency="USD", symbol=contract.symbol)
        return [SimpleNamespace(contract=c)]

    async def qualifyContractsAsync(self, *contracts):
        await self._maybe_hang(contracts[0].symbol)
        return [SimpleNamespace(conId=1000, symbol=c.symbol, secType="STK") for c in contracts]


def test_unanswered_contract_details_time_out_cache_nothing_and_do_not_starve(monkeypatch):
    monkeypatch.setattr(contracts_mod, "REQUEST_TIMEOUT_S", 0.1)
    cache, ib = contracts_mod.ConIdCache(), _HangingIB({"SPY"})

    async def go():
        with pytest.raises(TimeoutError):
            await cache.us_equity_underlying(ib, "SPY")
        assert await cache.us_equity_underlying(ib, "AAA") is True
        ib.hang.clear()
        assert await cache.us_equity_underlying(ib, "SPY") is True   # nothing was cached
    run(asyncio.wait_for(go(), 5))


def test_options_data_requests_are_bounded_and_cache_nothing_on_timeout():
    ib = _HangingIB({"SPY"})
    data = IbkrOptionsData(ib, request_timeout_s=0.1)

    async def go():
        with pytest.raises(TimeoutError):
            await data._qualify_underlying("SPY")
        assert (await data._qualify_underlying("AAA")).conId == 1000
        assert not any(sym == "SPY" for _, sym in data._underlying_con_ids)
    run(asyncio.wait_for(go(), 5))
