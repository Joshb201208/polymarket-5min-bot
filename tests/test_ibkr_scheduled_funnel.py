"""Scheduled native options through the actual broker stack, with synthetic TWS messages."""

import asyncio
import os
import math
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_agent.broker_epoch import stamp_new
from stock_agent.broker_factory import make_broker
from stock_agent.config import Config, ibkr_account_fingerprint, load_settings
from stock_agent.ibkr import fees
from stock_agent.ibkr.ib_types import AccountValue, BarData
from stock_agent.ledger import JobStatus
from stock_agent.scheduler import StockAgentScheduler
from stock_agent.state_store import StateStore
from tests.fakes.ibkr import Event, FakeGateway, FakeIbkr, IbkrBehaviour, write_gateway_marker
from tests.fakes.world import PLACEHOLDER_CREDENTIALS
from tests.test_options_desk_production_scan import _approve
from tests._preview_seam import previews_reenabled  # noqa: F401

_real_sleep = asyncio.sleep


class _MarginGateway(FakeGateway):
    def account_rows(self):
        # Supply the broker fields the actual margin projection requires.
        # These are synthetic values, not a prediction of the live account's
        # regime or transition time.
        # https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
        next_change = str(int((self.clock.now() + timedelta(hours=1)).timestamp()))
        rows = [row for row in super().account_rows() if row.tag not in {"TradingType-S", "LookAheadNextChange"}]
        return rows + [
            AccountValue(self.account, "TradingType-S", "RegT", "", ""),
            AccountValue(self.account, "LookAheadNextChange", next_change, "", ""),
        ]


class _MarketEventsIb(FakeIbkr):
    """TWS emits current tick fields after registering the subscription."""

    def __init__(self, gateway):
        super().__init__(gateway)
        self.pendingTickersEvent = Event("pendingTickers")
        self.permission_previews = []

    def reqMktData(self, contract, genericTickList="", snapshot=False, regulatorySnapshot=False,
                   mktDataOptions=None):
        ticker = super().reqMktData(contract, genericTickList, snapshot, regulatorySnapshot, mktDataOptions)
        ticks = [1, 2, 4] if contract.secType == "IND" else [1, 2, 13]
        if contract.secType == "IND" and "106" in genericTickList.split(","):
            ticker.impliedVolatility = .34
            ticks += [24]
        if contract.secType == "OPT" and "101" in genericTickList.split(","):
            ticker.putOpenInterest = ticker.callOpenInterest = 500
        ticker.ticks = [SimpleNamespace(tickType=code) for code in ticks]
        asyncio.get_running_loop().call_soon(self.pendingTickersEvent.emit, [ticker])
        return ticker

    async def reqContractDetailsAsync(self, contract):
        rows = await super().reqContractDetailsAsync(contract)
        for row in rows:
            if row.contract.secType == "OPT" and row.underSecType == "IND":
                row.lastTradeTime = "16:00"
        return rows

    async def whatIfOrderAsync(self, contract, order):
        assert order.whatIf is True
        self.permission_previews.append((contract, order))
        return await super().whatIfOrderAsync(contract, order)

    def placeOrder(self, contract, order):
        trade = super().placeOrder(contract, order)
        # Deliver the deferred broker acknowledgement after placeOrder returns,
        # even with the simulated exchange clock paused during the scan.
        asyncio.get_running_loop().call_soon(self.gateway.pump)
        return trade


def _seed_index(gateway):
    xsp = gateway.add_index("XSP")
    gateway.price(xsp, 499.99, 500.01, 500)
    dates = []
    day = gateway.clock.now_et().date()
    while len(dates) < 252:
        day -= timedelta(days=1)
        if gateway.clock.calendar.session(day):
            dates.append(day)
    dates.reverse()

    def bars(values):
        return [BarData(date=d.strftime("%Y%m%d"), open=v, high=v, low=v, close=v)
                for d, v in zip(dates, values, strict=True)]

    gateway.set_bars(xsp, "TRADES", bars([500 * math.exp(.01 * (i % 2)) for i in range(252)]))
    gateway.set_bars(xsp, "OPTION_IMPLIED_VOLATILITY", bars([.18 + .01 * (i % 9) for i in range(252)]))
    expiry = date(2026, 12, 28)
    legs = {}
    for strike, right, delta, bid, action in (
        (452, "P", -.15, 4.12, "BUY"), (454, "P", -.17, 4.54, "SELL"),
        (558, "C", .17, 4.61, "SELL"), (560, "C", .15, 4.19, "BUY"),
    ):
        leg = gateway.add_option("XSP", expiry, strike, right, cash_settled=True, european=True)
        # A marketable first-rung limit keeps the test deterministic, with no
        # fill sleeps, cancellation, or quote refresh from the background loop.
        gateway.price(leg, bid, bid)
        gateway.set_greeks(leg, delta=delta, impliedVol=.34, gamma=.01, theta=-.02, vega=.10, undPrice=500)
        legs[leg.conId] = (1, action)
    return legs


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
@pytest.mark.parametrize(("realtime_options", "attested", "actual_level"), [
    (True, True, 3), (False, True, 3), (True, False, 3), (True, True, 2),
], ids=["realtime-attested", "no-opra", "unattested", "what-if-denied"])
def test_scheduled_native_condor_without_vendor_keys(world, monkeypatch, realtime_options, attested, actual_level):
    asyncio.run(_scheduled_condor(world, monkeypatch, realtime_options, attested, actual_level))


async def _scheduled_condor(world, monkeypatch, realtime_options, attested, actual_level):
    # Adapter background polling must not advance the market clock.
    monkeypatch.setattr(asyncio, "sleep", _real_sleep)
    world.clock.set_et(2026, 11, 23, 9, 36)
    # Security 218be1e2: live is hard cash-only, so a Reg T (margin) account runs only on the
    # paper tuple (DU account, 127.0.0.1:4002, the strict paper marker, regime pinned regt)
    gateway = _MarginGateway(
        world.clock, behaviour=IbkrBehaviour(entity="IBLLC", opra_realtime=realtime_options, options_level=actual_level),
        account="DU0000001",
    )
    from stock_agent.ibkr import gateway_marker
    paper_mode = write_gateway_marker(world.data_dir / "gateway")
    monkeypatch.setattr(gateway_marker, "PAPER_MODE_FILE", Path(paper_mode))
    monkeypatch.setattr(gateway_marker, "_paper_health_uid", os.geteuid)
    expected_legs = _seed_index(gateway)
    ib = _MarketEventsIb(gateway)
    store = StateStore(world.data_dir / "state.db", clock=world.clock.now)
    store.open()
    try:
        epoch = stamp_new(store, "ibkr", world.clock.now())
    finally:
        store.close()
    settings = PLACEHOLDER_CREDENTIALS | {
        # The synthetic Gateway proves a write-enabled paper identity independently
        # from the Alpaca mode label, which permits a temporary local marker here.
        "BROKER": "ibkr", "STOCK_AGENT_MODE": "PAPER", "STOCK_DATA_DIR": str(world.data_dir),
        "IBKR_ALLOW_LIVE": "false", "IBKR_ACCOUNT": gateway.account, "IBKR_PORT": "4002",
        "IBKR_EXPECTED_REGIME": "regt", "IBKR_GATEWAY_MODE_FILE": paper_mode,
        "OPTIONS_ENGINE_V2": "true", "OPTIONS_DESK_ENABLED": "true", "OPTIONS_DESK_LEDGER": "true",
        "OPTIONS_EXEC_V2": "true", "OPTIONS_FAMILIES": "iron_condor",
        "ALPACA_API_KEY": "", "ALPACA_SECRET_KEY": "", "ORATS_API_TOKEN": "",
        "UNUSUAL_WHALES_API_KEY": "", "ORATS_ENABLED": "true", "UNUSUAL_WHALES_ENABLED": "true",
    }
    if attested:
        settings["IBKR_OPTIONS_LEVEL_ATTESTATION"] = f"3:{ibkr_account_fingerprint(gateway.account)}:{epoch.epoch_id}"
    config = Config.from_settings(load_settings(
        environ=settings, load_dotenv_file=False, require_runtime_secrets=False,
    ))
    broker = make_broker(config, ib=ib, clock=world.clock.now)
    # Populate the missing dated route row with a synthetic fee, not a live rate.
    monkeypatch.setattr(fees, "SCHEDULES", (replace(
        fees.SCHEDULES[0], effective=date(2026, 11, 23), exchange_max_per_contract=Decimal(".10"),
        sec_sell_reserve=Decimal(".01"),
    ),))
    world.openai.respond_with(lambda body: _approve(body, "iron_condor", "vol_rich"))
    scheduler = StockAgentScheduler(config, services=SimpleNamespace(broker=broker))
    evaluations = []
    evaluate = scheduler.options.evaluate_idea

    async def record_evaluation(*args, **kwargs):
        result = await evaluate(*args, **kwargs)
        evaluations.append(result)
        return result

    monkeypatch.setattr(scheduler.options, "evaluate_idea", record_evaluation)
    try:
        await scheduler.startup()
        snapshot = scheduler.ledger.last_snapshot()
        assert scheduler._reconciled and snapshot is not None, broker.session.health()
        assert broker.book_epoch_id == epoch.epoch_id
        assert (await broker.get_account()).options_trading_level is None
        scheduler._drive_desk_stress(snapshot)
        assert scheduler._desk_provider.context.current_ibkr_policy(world.clock.now()) is not None
        world.clock.set_et(2026, 11, 23, 10, 15)
        await scheduler.calendar.refresh()
        await scheduler.engine.run_normalise()
        await scheduler._sync_session_broker("synthetic scheduled scan")
        await scheduler.calendar.refresh()
        gate = await scheduler._option_order_gate("entry")
        assert gate.allowed, gate
        now = world.clock.now()
        bounds = scheduler._options_window(world.clock.now_et())
        assert bounds is not None
        scan = scheduler._desk_schedule.claim(now, *bounds)
        assert scan is not None and ":scheduled:" in scan.key and not scan.nominations
        outcome = await scheduler._run_desk_scan(scan)
        assert outcome.status == JobStatus.DONE, outcome
        assert not world.net.requests(service="orats")
        assert not world.net.requests(service="uw")
        if not realtime_options or not attested:
            assert not gateway.orders and not world.openai.prompts and not ib.permission_previews, outcome
            reason = "preview_rejected" if attested else "option_permission_waiting"
            assert outcome.detail["no_idea_reasons"].get(reason) == 1, outcome
            return
        assert len(world.openai.prompts) == 1, outcome
        if actual_level < 3:
            assert not gateway.orders and len(ib.permission_previews) == 1, (outcome, evaluations)
            denied, = evaluations
            assert denied.reason == "IBKR option permission not available for this family"
            assert not denied.final and not denied.opened
            assert broker.option_permission_state()["iron_condor"]["state"] == "dark"
            return
        assert len(gateway.orders) == 1, (outcome, evaluations)
        opened, = evaluations
        assert opened.opened and opened.reason == "opened", opened
        order, = gateway.orders.values()
        assert order.contract.secType == "BAG"
        assert order.order.orderType == "LMT" and order.order.action == "BUY"
        assert order.order.totalQuantity == 1 and order.order.lmtPrice < 0 and not order.order.whatIf
        assert order.filled == 1 and order.avg_price < 0
        assert {leg.conId: (leg.ratio, leg.action) for leg in order.contract.comboLegs} == expected_legs
        (preview_contract, preview_order), = ib.permission_previews
        assert preview_contract.secType == "BAG"
        assert {leg.conId: (leg.ratio, leg.action) for leg in preview_contract.comboLegs} == expected_legs
        assert preview_order.totalQuantity == 1 and preview_order.lmtPrice == order.order.lmtPrice
    finally:
        await scheduler._cleanup()
