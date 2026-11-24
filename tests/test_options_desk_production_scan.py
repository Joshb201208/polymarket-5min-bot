"""Release gate: real scheduler, clients, funnel, risk and order path; fake HTTP."""

import asyncio
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from stock_agent.config import Config
from stock_agent.ledger import JobStatus, ThesisRole
from stock_agent.options_desk_schedule import Nomination
from stock_agent.scheduler import StockAgentScheduler
from tests.fakes.providers import CannedService, LLMReply
from tests.fakes.world import PLACEHOLDER_CREDENTIALS
from tests.options_desk_shapes import seed_bs_chain
from tests.options_support import main_config


class _SyntheticUW(CannedService):
    name = "uw"
    hosts = ("api.unusualwhales.com",)

    def defaults(self):
        self.on("GET", "/api/option-trades/flow-alerts", {"data": []})


@pytest.mark.parametrize(("family", "direction"), [
    ("long_call", "BUY"), ("call_debit_spread", "BUY"),
    ("long_put", "BEARISH"), ("put_debit_spread", "BEARISH"),
])
def test_scheduled_directional_families_do_not_need_vendor_keys(world, monkeypatch, family, direction):
    asyncio.run(_scheduled_directional_without_keys(world, monkeypatch, family, direction))


async def _scheduled_directional_without_keys(world, monkeypatch, family, direction):
    world.clock.advance(minutes=45)
    monkeypatch.delenv("ORATS_API_TOKEN", raising=False)
    monkeypatch.delenv("UNUSUAL_WHALES_API_KEY", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    symbol = "ZZZ"
    config = main_config(
        MODE="PAPER", STOCK_DATA_DIR=world.data_dir, PRIORITY_SYMBOLS=symbol,
        OPTIONS_ENGINE_V2=True, OPTIONS_DESK_ENABLED=True, OPTIONS_DESK_LEDGER=True, OPTIONS_EXEC_V2=True,
        OPTIONS_FAMILIES=f"{family},put_credit_spread,call_credit_spread,iron_condor,long_straddle,long_strangle",
        ORATS_ENABLED=True, ORATS_API_TOKEN="", UNUSUAL_WHALES_ENABLED=True, UNUSUAL_WHALES_API_KEY="",
        **PLACEHOLDER_CREDENTIALS,
    )
    world.price(symbol, 100)
    world.alpaca.set_options_level(3)
    seed_bs_chain(world.alpaca, symbol, 100, today=world.clock.now_et().date(), vol=.24, half_spread=.01)

    async def install_thesis(sched):
        now = world.clock.now()
        assert symbol in (await sched.prices.get_quotes([symbol], purpose="order_sizing")).quotes
        await sched.research_sources.background((symbol,))
        sched.ledger.record_thesis(
            symbol, {"draft": {"symbol": symbol, "direction": direction}, "raw_conviction": 10,
                     "effective_conviction": 10, "generated_at": now.isoformat(), "inputs_as_of": now.isoformat()},
            ThesisRole.ENTRY_CANDIDATE, source="synthetic", generated_at=now, activate=True,
        )
        verdict = sched.options.gate.is_entry_eligible(symbol, now)
        assert verdict.ok, verdict

    sched = StockAgentScheduler(config)
    try:
        outcome, why = await _run_production_slot(sched, world, symbol, install_state=install_thesis)
        assert not world.openai.prompts  # F hands off an existing verified equity thesis.
        orders = world.orders_sent()
        assert orders, (outcome, why)
        assert orders[0].status == 200
        is_spread = family.endswith("_spread")
        assert (orders[0].json.get("order_class") == "mleg") == is_spread
        assert Decimal(str(orders[0].json["qty"])) == 1
        assert Decimal(str(orders[0].json["limit_price"])) > 0
        assert not world.net.requests(service="orats")
        assert not world.net.requests(service="uw")
    finally:
        await sched._cleanup()


@pytest.mark.parametrize(("family", "orats_key"), [
    ("long_straddle", True), ("long_strangle", True), ("long_straddle", False), ("long_strangle", False),
    ("put_credit_spread", False), ("call_credit_spread", False), ("iron_condor", False),
], ids=["straddle-submits", "strangle-submits", "required-key-missing-straddle", "required-key-missing-strangle",
        "required-key-missing-put-credit", "required-key-missing-call-credit", "required-key-missing-condor"])
def test_scheduled_scan_production_http_only(world, monkeypatch, family, orats_key):
    asyncio.run(_scheduled_scan(world, monkeypatch, family, orats_key))


async def _scheduled_scan(world, monkeypatch, family, orats_key):
    symbol = "SPY" if family == "iron_condor" else "ZZZ"
    event, expiry = date(2026, 11, 25), date(2026, 12, 4)
    world.clock.advance(minutes=45)
    monkeypatch.delenv("ORATS_API_TOKEN", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    config = Config(
        MODE="PAPER", PRIORITY_SYMBOLS=[symbol],
        OPTIONS_ENGINE_V2=True, OPTIONS_DESK_ENABLED=True, OPTIONS_DESK_LEDGER=True, OPTIONS_EXEC_V2=True,
        OPTIONS_FAMILIES=[family], ORATS_ENABLED=True,
        ORATS_API_TOKEN="synthetic-orats" if orats_key else "",
        UNUSUAL_WHALES_ENABLED=True, UNUSUAL_WHALES_API_KEY="a" * 40 if orats_key else "",
    )
    world.net.add(_SyntheticUW(world.clock))
    world.price(symbol, 100)
    world.alpaca.set_options_level(3)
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
    bought = _seed_long_vol_chain(world, symbol, expiry, family)

    def choose(body):
        assert body["tools"] == [] and body["store"] is False
        packet = json.loads(body["input"])
        return _approve(body, family, "event_vol")

    world.openai.respond_with(choose)

    sched = StockAgentScheduler(config)
    try:
        outcome, why = await _run_production_slot(sched, world, symbol)
        if not orats_key:
            world.assert_no_orders()
            assert outcome.detail["no_idea_reasons"] == {"orats_missing_key": 1}
            assert not world.net.requests(service="orats")
            assert not world.net.requests(service="uw")
            assert not world.openai.prompts
            return
        assert len(world.openai.prompts) == 1, (outcome, why)
        orders = world.orders_sent()
        assert len(orders) == 1, (outcome, orders)
        order = orders[0]
        assert order.status == 200
        assert order.json["order_class"] == "mleg"
        assert Decimal(str(order.json["qty"])) == 1
        assert Decimal(str(order.json["limit_price"])) > 0
        assert {leg["symbol"] for leg in order.json["legs"]} == bought
        assert {leg["position_intent"] for leg in order.json["legs"]} == {"buy_to_open"}
    finally:
        await sched._cleanup()


def _approve(body, family, proof_kind):
    packet = json.loads(body["input"])
    assert packet["template_id"] == family and packet["proof_kind"] == proof_kind
    return LLMReply(json.dumps({
        "candidate_id": packet["candidate_id"], "template_id": family, "verdict": "nominate",
        "claim_ids": packet["claims"], "veto": "none", "priority": 2,
    }), input_tokens=320, output_tokens=92)


def _seed_long_vol_chain(world, symbol, expiry, family):
    strikes = [(100, .50, 2.95, 3.05)]
    if family == "long_strangle":
        strikes.extend([(97, .66, 1.83, 1.87), (103, .34, 1.83, 1.87)])
    base = world.orats.strike_rows[symbol][0]
    rows, bought = [], set()
    for strike, delta, bid, ask in strikes:
        for contract in world.alpaca.add_option_chain(symbol, expiry, [strike]):
            world.alpaca.set_option_quote(contract.symbol, bid, ask)
            if (family == "long_straddle" or strike == 97 and contract.type == "put"
                    or strike == 103 and contract.type == "call"):
                bought.add(contract.symbol)
        rows.append(dict(base) | {
            "expirDate": expiry.isoformat(), "dte": (expiry - world.clock.now_et().date()).days,
            "strike": strike, "delta": delta, "callBidPrice": bid, "callAskPrice": ask,
            "putBidPrice": bid, "putAskPrice": ask,
        })
    world.orats.strike_rows[symbol] = rows
    return bought


@pytest.mark.parametrize(("family", "case", "reason"), [
    ("long_straddle", "clear", None),
    ("long_strangle", "clear", None),
    ("long_straddle", "benchmark-with-no-issuer-earnings", None),
    ("long_straddle", "earnings-session-12", "cheap_vol_earnings_overlap"),
    ("long_straddle", "calendar-missing", "event_unconfirmed"),
    ("long_strangle", "unmatched-forecast", "orats_surface_unavailable"),
    ("long_strangle", "stale-summary", "orats_surface_stale"),
])
def test_scheduled_cheap_vol_uses_matched_forecast_and_clear_12_sessions(world, family, case, reason):
    asyncio.run(_scheduled_cheap(world, family, case, reason))


async def _scheduled_cheap(world, family, case, reason):
    benchmark = case == "benchmark-with-no-issuer-earnings"
    symbol, expiry, earnings = "SPY" if benchmark else "ZZZ", date(2026, 12, 24), date(2027, 1, 14)
    world.clock.advance(minutes=45)
    config = Config(
        MODE="PAPER", PRIORITY_SYMBOLS=[symbol],
        OPTIONS_ENGINE_V2=True, OPTIONS_DESK_ENABLED=True, OPTIONS_DESK_LEDGER=True, OPTIONS_EXEC_V2=True,
        OPTIONS_FAMILIES=[family], ORATS_ENABLED=True, ORATS_API_TOKEN="synthetic-orats",
    )
    world.price(symbol, 100)
    world.alpaca.set_options_level(3)
    world.orats.seed_synthetic_symbol(symbol, spot=100)
    core = world.orats.core_rows[symbol]
    # Deliberately misleading other forecast horizons. These rungs fit the
    # 20-session 0.40 forecast, not the 0.05 alternate values.
    core.update(nextErn=earnings.isoformat(), nextErnTod=3, orIvXern20d=30, orFcst20d=40,
                orFcst30d=5, orFcstInf=5)
    if benchmark:
        core.pop("nextErn")
    world.orats.ivrank_rows[symbol]["ivPct1y"] = 35
    if case == "unmatched-forecast":
        del core["orFcst20d"]
    if case == "stale-summary":
        world.orats.summary_rows[symbol]["quoteDate"] = (world.clock.now() - timedelta(minutes=3)).isoformat()
    listed = date(2026, 12, 10) if case == "earnings-session-12" else earnings
    world.finnhub.on("GET", "/api/v1/calendar/earnings", {
        "earningsCalendar": [] if benchmark or case == "calendar-missing" else [
            {"symbol": symbol, "date": listed.isoformat(), "hour": "amc"},
        ],
    })
    bought = _seed_long_vol_chain(world, symbol, expiry, family)
    world.openai.respond_with(lambda body: _approve(body, family, "vol_cheap"))
    sched = StockAgentScheduler(config)
    try:
        outcome, why = await _run_production_slot(sched, world, symbol)
        if reason:
            assert why == reason, outcome
            assert outcome.detail["no_idea_reasons"] == {reason: 1}, outcome
            world.assert_no_orders()
            assert not world.openai.prompts
            return
        assert len(world.openai.prompts) == 1, (outcome, why)
        orders = world.orders_sent()
        assert len(orders) == 1, (outcome, why)
        order = orders[0]
        assert order.status == 200 and order.json["order_class"] == "mleg"
        assert Decimal(str(order.json["qty"])) == 1
        assert 3 < Decimal(str(order.json["limit_price"])) < 8
        assert {leg["symbol"] for leg in order.json["legs"]} == bought
        assert {leg["position_intent"] for leg in order.json["legs"]} == {"buy_to_open"}
    finally:
        await sched._cleanup()


async def _run_production_slot(sched, world, symbol, *, install_state=None):
    await sched.startup()
    # Exercise the real first-run broker policy and asset refresh before
    # claiming a slot, rather than overriding readiness or admission.
    await sched.engine.run_normalise()
    assert await sched._reconcile_scheduler("normalise completed")
    await sched._job_tasks["assets_startup"]
    if install_state is not None:
        await install_state(sched)
    gate = await sched._option_order_gate("entry")
    assert gate.allowed, gate
    now = world.clock.now()
    bounds = sched._options_window(now.astimezone(sched.calendar.state.session.opens_at.tzinfo))
    assert bounds is not None
    scan = sched._desk_schedule.claim(now, *bounds)
    assert scan and ":scheduled:" in scan.key and not scan.nominations
    outcome = await sched._run_desk_scan(scan)
    assert outcome.status == JobStatus.DONE, outcome
    nomination = Nomination(f"{scan.key}:{symbol}", "orats_scan", symbol)
    return outcome, sched._desk_provider.snapshot.reason(nomination)


@pytest.mark.parametrize(("family", "macro_release"), [
    ("put_credit_spread", False),
    ("call_credit_spread", False),
    ("iron_condor", False),
    ("iron_condor", True),
])
def test_scheduled_rich_vol_credit_lanes(world, family, macro_release):
    asyncio.run(_scheduled_credit(world, family, macro_release))


@pytest.mark.parametrize(("day", "reason"), [
    (date(2026, 11, 23), None),
    (date(2026, 11, 24), "macro_release_buffer"),
    (date(2027, 12, 29), "macro_calendar_unavailable"),
], ids=["official-clear", "official-jobs-buffer", "official-horizon-uncovered"])
def test_scheduled_condor_falls_back_to_official_calendar_when_wham_absent(world, day, reason):
    world.clock.set_et(day.year, day.month, day.day, 9, 30)
    asyncio.run(_scheduled_credit(world, "iron_condor", False, use_wham=False, macro_reason=reason))


@pytest.mark.parametrize(("scan_day", "earliest", "timing", "cutoff"), [
    (date(2026, 11, 23), date(2026, 12, 3), "", None),
    (date(2026, 11, 23), date(2026, 12, 4), "", "2026-12-03T21:00:00+00:00"),
    (date(2026, 11, 23), date(2026, 12, 4), "amc", "2026-12-03T21:00:00+00:00"),
    (date(2026, 11, 23), date(2026, 12, 4), "bmo", "2026-12-03T21:00:00+00:00"),
    (date(2026, 12, 15), date(2026, 12, 28), "amc", "2026-12-24T18:00:00+00:00"),
], ids=["session-seven-blocked", "session-eight-unknown", "session-eight-after-close",
        "session-eight-before-open", "early-close-cutoff"])
def test_scheduled_credit_r10_uses_earlier_source_session_boundary(world, scan_day, earliest, timing, cutoff):
    world.clock.set_et(scan_day.year, scan_day.month, scan_day.day, 9, 30)
    asyncio.run(_scheduled_credit(world, "put_credit_spread", False, earliest=earliest, timing=timing, cutoff=cutoff))


async def _scheduled_credit(world, family, macro_release, *, earliest=None, timing="amc", cutoff=None,
                            use_wham=True, macro_reason=None):
    etf = family == "iron_condor"
    symbol = "SPY" if etf else "ZZZ"
    expiry = world.clock.now_et().date() + timedelta(days=31)
    earnings = expiry + timedelta(days=21)
    world.clock.advance(minutes=45)
    config = Config(
        MODE="PAPER", PRIORITY_SYMBOLS=[symbol],
        OPTIONS_ENGINE_V2=True, OPTIONS_DESK_ENABLED=True, OPTIONS_DESK_LEDGER=True, OPTIONS_EXEC_V2=True,
        OPTIONS_FAMILIES=[family], ORATS_ENABLED=True, ORATS_API_TOKEN="synthetic-orats",
    )
    world.price(symbol, 100)
    close = {"put_credit_spread": 99, "call_credit_spread": 101, "iron_condor": 100}[family]
    world.alpaca.seed_daily_bars(symbol, [close] * 20)
    world.alpaca.set_options_level(3)
    world.orats.seed_synthetic_symbol("SPY")
    world.orats.seed_synthetic_symbol(symbol, spot=100)
    world.orats.ivrank_rows[symbol]["ivPct1y"] = 75
    world.orats.core_rows[symbol].update(
        nextErn=earnings.isoformat(), nextErnTod=3, orIvXern20d=28, orFcst20d=19,
    )
    world.finnhub.on("GET", "/api/v1/calendar/earnings", {
        # Independently earlier; ORATS still lists the later date. The cutoff
        # must not advance, even when Finnhub says after close on release day.
        "earningsCalendar": [{"symbol": symbol, "date": (earliest or earnings).isoformat(), "hour": timing}],
    })
    if etf and use_wham:
        today = world.clock.now_et().date()
        event_day = today + timedelta(days=2)
        dates = [today + timedelta(days=i) for i in range(16)]
        world.orats.wham_rows[symbol] = {
            "ticker": symbol, "tradeDate": today.isoformat(), "quoteDate": world.clock.now().isoformat(),
            "calendar": [
                {"date": day.isoformat(), "eventType": "FOMC", "timeEt": "14:00"}
                if macro_release and day == event_day else {"date": day.isoformat(), "eventType": "other"}
                for day in dates if day.weekday() < 5
            ],
        }
    row = world.orats.strike_rows[symbol][0]
    strikes = [(90, .90, ".34", ".36"), (95, .80, "1.42", "1.44"),
               (105, .20, "1.42", "1.44"), (110, .10, ".34", ".36")]
    world.orats.strike_rows[symbol] = []
    for strike, delta, bid, ask in strikes:
        contracts = world.alpaca.add_option_chain(symbol, expiry, [strike])
        if cutoff is not None:
            # Give the expiry-spanning case a marketable first quote so it
            # proves persistence on a held position, not a canceled ticket.
            ask = bid
        for contract in contracts:
            world.alpaca.set_option_quote(contract.symbol, float(bid), float(ask))
        world.orats.strike_rows[symbol].append(dict(row) | {
            "expirDate": expiry.isoformat(), "dte": 31, "strike": strike, "delta": delta,
            "callBidPrice": float(bid), "callAskPrice": float(ask),
            "putBidPrice": float(bid), "putAskPrice": float(ask),
        })

    def choose(body):
        packet = json.loads(body["input"])
        assert packet["template_id"] == family and packet["proof_kind"] == "vol_rich"
        if earliest is not None:
            assert "ex_earnings_iv_pair" in packet["claims"]
        return LLMReply(json.dumps({
            "candidate_id": packet["candidate_id"], "template_id": family, "verdict": "nominate",
            "claim_ids": packet["claims"], "veto": "none", "priority": 2,
        }), input_tokens=320, output_tokens=92)

    world.openai.respond_with(choose)
    sched = StockAgentScheduler(config)
    try:
        outcome, why = await _run_production_slot(sched, world, symbol)
        if macro_release or macro_reason:
            reason = macro_reason or "macro_release_buffer"
            assert why == reason, outcome
            assert outcome.detail["no_idea_reasons"] == {reason: 1}, outcome
            world.assert_no_orders()
            assert not world.openai.prompts
            return
        if earliest is not None and cutoff is None:
            assert why == "earnings_overlap", outcome
            assert outcome.detail["no_idea_reasons"] == {"earnings_overlap": 1}, outcome
            world.assert_no_orders()
            assert not world.openai.prompts
            return
        assert len(world.openai.prompts) == 1, (outcome, why)
        orders = world.orders_sent()
        assert len(orders) == 1, (outcome, why, orders)
        order = orders[0]
        assert order.status == 200
        assert order.json["order_class"] == "mleg"
        assert Decimal(str(order.json["qty"])) == 1
        assert Decimal(str(order.json["limit_price"])) < 0
        assert len(order.json["legs"]) == (4 if etf else 2)
        if cutoff is not None:
            sched.options.load_state()
            assert len(sched.options.live()) == 1, [(s.state, s.notes) for s in sched.options.structures]
            active, = sched.options.live()
            assert active.earnings_date == earliest.isoformat()
            assert active.earnings_cutoff_at == cutoff
            assert active.earnings_session_distance == 8
    finally:
        await sched._cleanup()
