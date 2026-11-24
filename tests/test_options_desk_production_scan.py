"""Release gate: real scheduler, clients, funnel, risk and order path; fake HTTP."""

import asyncio
import json
from datetime import date
from decimal import Decimal

import pytest

from stock_agent.config import Config
from stock_agent.ledger import JobStatus
from stock_agent.options_desk_schedule import Nomination
from stock_agent.scheduler import StockAgentScheduler
from tests.fakes.providers import CannedService, LLMReply


class _SyntheticUW(CannedService):
    name = "uw"
    hosts = ("api.unusualwhales.com",)

    def defaults(self):
        self.on("GET", "/api/option-trades/flow-alerts", {"data": []})


@pytest.mark.parametrize("orats_key", [True, False], ids=["straddle-submits", "required-key-missing"])
def test_scheduled_scan_production_http_only(world, monkeypatch, orats_key):
    asyncio.run(_scheduled_scan(world, monkeypatch, orats_key))


async def _scheduled_scan(world, monkeypatch, orats_key):
    symbol = "ZZZ"
    event, expiry = date(2026, 11, 25), date(2026, 12, 4)
    world.clock.advance(minutes=45)
    monkeypatch.delenv("ORATS_API_TOKEN", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    config = Config(
        MODE="PAPER", PRIORITY_SYMBOLS=[symbol],
        OPTIONS_ENGINE_V2=True, OPTIONS_DESK_ENABLED=True, OPTIONS_DESK_LEDGER=True, OPTIONS_EXEC_V2=True,
        OPTIONS_FAMILIES=["long_straddle"], ORATS_ENABLED=True,
        ORATS_API_TOKEN="synthetic-orats" if orats_key else "",
        UNUSUAL_WHALES_ENABLED=True, UNUSUAL_WHALES_API_KEY="a" * 40,
    )
    world.net.add(_SyntheticUW(world.clock))
    world.price(symbol, 100)
    world.alpaca.set_options_level(3)
    contracts = world.alpaca.add_option_chain(symbol, expiry, [100])
    for contract in contracts:
        world.alpaca.set_option_quote(contract.symbol, 2.95, 3.05)
    world.finnhub.on("GET", "/api/v1/calendar/earnings", {
        "earningsCalendar": [{"symbol": symbol, "date": event.isoformat(), "hour": "amc"}],
    })
    world.orats.seed_synthetic_symbol("SPY")
    world.orats.seed_synthetic_symbol(symbol, spot=100)
    core = world.orats.core_rows[symbol]
    core.update(nextErn=event.isoformat(), nextErnTod=3)
    for i, year_month in enumerate(((2026, 8), (2026, 5), (2026, 2), (2025, 11), (2025, 8), (2025, 5)), 1):
        core[f"ernDate{i}"] = date(*year_month, 10).isoformat()
        core[f"ernMv{i}"] = -10 if i % 2 else 10
    world.orats.summary_rows[symbol]["impliedEarningsMove"] = .05
    world.orats.strike_rows[symbol][0].update(
        expirDate=expiry.isoformat(), dte=11,
        callBidPrice=2.95, callAskPrice=3.05, putBidPrice=2.95, putAskPrice=3.05, delta=.50,
    )

    def choose(body):
        assert body["tools"] == [] and body["store"] is False
        packet = json.loads(body["input"])
        assert packet["template_id"] == "long_straddle" and packet["proof_kind"] == "event_vol"
        return LLMReply(json.dumps({
            "candidate_id": packet["candidate_id"], "template_id": "long_straddle", "verdict": "nominate",
            "claim_ids": packet["claims"], "veto": "none", "priority": 2,
        }), input_tokens=320, output_tokens=92)

    world.openai.respond_with(choose)

    sched = StockAgentScheduler(config)
    try:
        await sched.startup()
        # Exercise the real first-run broker policy and asset refresh before
        # claiming a slot, rather than wiring readiness or admission in tests.
        await sched.engine.run_normalise()
        assert await sched._reconcile_scheduler("normalise completed")
        await sched._job_tasks["assets_startup"]
        gate = await sched._option_order_gate("entry")
        assert gate.allowed, gate
        now = world.clock.now()
        bounds = sched._options_window(now.astimezone(sched.calendar.state.session.opens_at.tzinfo))
        assert bounds is not None
        scan = sched._desk_schedule.claim(now, *bounds)
        assert scan and ":scheduled:" in scan.key and not scan.nominations
        outcome = await sched._run_desk_scan(scan)
        assert outcome.status == JobStatus.DONE, outcome
        if not orats_key:
            world.assert_no_orders()
            assert "orats_missing_key" in str(outcome.detail)
            assert not world.net.requests(service="orats")
            assert not world.openai.prompts
            return
        why = sched._desk_provider.snapshot.reason(Nomination(f"{scan.key}:{symbol}", "orats_scan", symbol))
        assert len(world.openai.prompts) == 1, (outcome, why)
        orders = world.orders_sent()
        assert len(orders) == 1, (outcome, orders)
        order = orders[0]
        assert order.status == 200
        assert order.json["order_class"] == "mleg"
        assert Decimal(str(order.json["qty"])) == 1
        assert Decimal(str(order.json["limit_price"])) > 0
        assert {leg["symbol"] for leg in order.json["legs"]} == {c.symbol for c in contracts}
        assert {leg["position_intent"] for leg in order.json["legs"]} == {"buy_to_open"}
    finally:
        await sched._cleanup()
