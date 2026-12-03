"""Actual scheduler boot and order gates against a synthetic Gateway lifecycle."""

import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from stock_agent import broker_epoch
from stock_agent.broker import AlpacaClient, BrokerError
from stock_agent.config import Config, load_settings
from stock_agent.health import HealthState
from stock_agent.ibkr import IBKR_CAPABILITIES
from stock_agent.scheduler import StockAgentScheduler
from stock_agent.settlement import settle_date
from tests.fakes.ibkr import FakeGateway, FakeIbkr
from tests.options_support import main_config


@pytest.fixture(autouse=True)
def _isolate_data_dir(world, monkeypatch):
    monkeypatch.setenv("STOCK_DATA_DIR", str(world.data_dir))


class _Gateway(AlpacaClient):
    """Synthetic lifecycle, reusing offline fixtures for normalized broker models."""

    capabilities = IBKR_CAPABILITIES
    ready = False
    writable = False
    connection_generation = 0
    account_fingerprint = "123456789abc"
    status_reason = "must-not-be-displayed"
    write_admission = None
    closed = False

    async def connect(self):
        return self.ready

    @property
    def is_paper(self):
        return False

    def set_write_admission(self, callback):
        self.write_admission = callback

    def set_entry_pause(self, callback):
        self.entry_pause = callback

    async def get_clock(self):
        if not self.ready:
            raise BrokerError("network", "Gateway unavailable")
        return await super().get_clock()

    async def aclose(self):
        self.closed = True
        await super().close()


def _make(*, ready=False, writable=False):
    conf = main_config(OPTIONS_DESK_ENABLED=True, OPTIONS_ENGINE_V2=True,
                       OPTIONS_DESK_LEDGER=True, OPTIONS_MODE="defined_risk")
    # Deliberately incompatible Alpaca host in scheduler configuration; the
    # injected broker still uses the synthetic transport's normal paper URLs.
    gateway = _Gateway(config=conf)
    gateway.ready = ready
    gateway.writable = writable
    conf.ALPACA_BASE_URL = "https://unused.invalid"
    conf.BROKER = "ibkr"
    return StockAgentScheduler(conf, services=SimpleNamespace(broker=gateway)), gateway


def test_boot_offline_and_recovery_require_current_stock_and_option_reconcile(world, monkeypatch):
    async def check():
        world.clock.set_et(2026, 11, 24, 10, 15)
        sched, gateway = _make()
        try:
            await sched.startup()
            assert sched._state_ready and not sched._reconciled
            assert "Gateway is disconnected" in gateway.write_admission()
            assert gateway.entry_pause.__func__.__name__ == "_entry_pause_now"    # the probe's final gate
            assert not (await sched.market_gate("protection")).allowed
            assert sched.health.status("ibkr", "broker").state is HealthState.UNHEALTHY
            assert sched.health.status("alpaca", "broker") is None
            assert sum("IBKR Gateway is unavailable" in row.event.title for row in sched.alerts.outbox) == 1
            assert all("must-not-be-displayed" not in row.event.body for row in sched.alerts.outbox)

            gateway.ready = gateway.writable = True
            gateway.connection_generation = 1
            assert "not been verified" in gateway.write_admission()
            await sched._sync_session_broker("fake supervisor reconnected")
            assert sched._reconciled
            assert not gateway.write_admission()
            assert (await sched.market_gate("protection")).allowed
            assert sched._reconciled_broker_generation == gateway.connection_generation
            assert sched.health.status("ibkr", "broker").state is HealthState.HEALTHY
            assert sum("IBKR Gateway recovered" in row.event.title for row in sched.alerts.outbox) == 1

            # An async gate started before another loss/reconnect must recheck.
            async def reconnect_during_clock(*args, **kwargs):
                gateway.connection_generation += 1
                return SimpleNamespace(allowed=True)

            # Prime unrelated start-up gates to isolate the generation guard.
            sched._normalised = True
            await sched.calendar.refresh()
            assert (await sched._option_order_gate("entry")).allowed
            assert gateway.write_admission() is None
            monkeypatch.setattr(sched.calendar, "market_gate", reconnect_during_clock)
            assert not (await sched.market_gate("entry", rule="options_entry")).allowed
            assert "not been verified" in gateway.write_admission()

            await sched._sync_session_broker("new clean generation")
            assert sched._reconciled
            assert "entry conditions changed" in gateway.write_admission()

            monkeypatch.setattr(sched.options, "reconcile", AsyncMock(return_value=SimpleNamespace(
                clean=False, deliveries=[],
            )))
            await sched._sync_session_broker("contested inventory")
            assert not sched._reconciled
            assert not (await sched._option_order_gate("entry")).allowed
            world.assert_no_orders()
        finally:
            await sched._cleanup()
        assert gateway.closed

    asyncio.run(check())


def test_clean_read_only_uses_broker_reads_but_never_normalises_or_monitors(world, monkeypatch, caplog):
    async def check():
        world.clock.set_et(2026, 11, 24, 10, 15)
        sched, gateway = _make(ready=True)
        monkeypatch.setattr(sched.engine, "resume", AsyncMock(side_effect=AssertionError))
        try:
            await sched.startup()
            assert (await gateway.get_account()).equity > 0
            assert broker_epoch.read(sched.store).account_fp is None
            assert sched.ledger.last_snapshot() is None
            assert "read-only" in gateway.write_admission()
            await sched._drive_order_lane(world.clock.now_et())
            await sched._drive_options_monitor(world.clock.now_et())
            assert not sched.engine.resume.await_count
            assert sched._order_task is None and sched._options_task is None
            assert not (await sched._option_order_gate("exit")).allowed
            assert not any("IBKR" in row.event.title and row.event.severity == "critical"
                           for row in sched.alerts.outbox)
            assert "broker_unhealthy" in sched.health.research_entry_blockers("ZZZ", world.clock.now())
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    with caplog.at_level("INFO", logger="stock_agent.scheduler"):
        asyncio.run(check())
    assert caplog.text.count("IBKR is read-only. Stock normalization") == 1


def test_account_mismatch_cannot_resume_or_reconcile_on_reconnect(world, monkeypatch):
    async def check():
        world.clock.set_et(2026, 11, 24, 10, 15)
        sched, gateway = _make(ready=True, writable=True)
        try:
            await sched.startup()
            assert broker_epoch.read(sched.store).account_fp == gateway.account_fingerprint
            resume, refresh = AsyncMock(), AsyncMock()
            monkeypatch.setattr(sched.engine, "resume", resume)
            monkeypatch.setattr(sched, "_reconcile_scheduler", refresh)
            gateway.connection_generation += 1
            gateway.account_fingerprint = "abcdef123456"
            assert await sched._sync_session_broker("wrong account") is None
            assert not sched._reconciled
            resume.assert_not_awaited()
            refresh.assert_not_awaited()
            assert "has not been verified" in gateway.write_admission()
            assert broker_epoch.read(sched.store).account_fp != gateway.account_fingerprint
            assert not (await sched.market_gate("protection")).allowed
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_no_alpaca_data_blocks_stock_entry_only_on_native_broker(world):
    async def check():
        world.clock.set_et(2026, 11, 24, 10, 15)
        sched, gateway = _make(ready=True, writable=True)
        sched.config.ALPACA_API_KEY = ""
        sched.config.ALPACA_SECRET_KEY = ""
        try:
            await sched.startup()
            await sched._refresh_assets()
            await sched._refresh_assets()
            sched._normalised = True
            assert "stock research data unavailable" == (await sched.market_gate("entry")).reason
            assert (await sched._option_order_gate("entry")).allowed
            assert (await sched.market_gate("exit")).allowed
            assert gateway.write_admission() is None
            assert sched._option_universe()[0] == "XSP"
            assert sched._options_report_quote_grade() == "unavailable"
            sched._desk_provider.option_quote_grade = lambda now: "realtime"
            assert sched._options_report_quote_grade() == "realtime"
            assert sum("Stock research data unavailable" in row.event.title for row in sched.alerts.outbox) == 1
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_runtime_settings_boot_real_ibkr_factory_without_alpaca_secrets(world, monkeypatch):
    async def check():
        world.clock.set_et(2026, 11, 24, 10, 15)
        gateway = FakeGateway(world.clock)
        gateway.add_stock("SPY")
        transport = FakeIbkr(gateway)
        monkeypatch.setattr("stock_agent.ibkr.ib_api.make_ib", lambda: transport)
        monkeypatch.delenv("BROKER", raising=False)
        settings = load_settings(environ={
            "BROKER": "ibkr",
            "IBKR_ACCOUNT": gateway.account,
            "IBKR_ALLOW_LIVE": "false",
            "STOCK_DATA_DIR": str(world.data_dir),
            "OPTIONS_DESK_ENABLED": "true",
            "OPTIONS_DESK_LEDGER": "true",
            "OPTIONS_ENGINE_V2": "true",
            "OPTIONS_MODE": "close_only",
        }, require_runtime_secrets=True)
        cfg = Config.from_settings(settings)
        assert cfg.BROKER == "ibkr" and not cfg.ALPACA_API_KEY and not cfg.ALPACA_SECRET_KEY
        sched = StockAgentScheduler(cfg)
        try:
            await sched.startup()
            assert sched._state_ready and sched.broker.ready and not sched.broker.writable
            assert sched.broker.capabilities.name == "ibkr"
            assert sched.ledger.next_session == sched.calendar.next_session
            assert settle_date(date(2026, 11, 24), sched.ledger.next_session) == date(2026, 11, 25)
            # The Wednesday sale settles Friday: Thanksgiving is not a session.
            assert settle_date(date(2026, 11, 25), sched.ledger.next_session) == date(2026, 11, 27)
            assert (await sched.broker.get_account()).equity > 0
            assert await sched.broker.get_positions() == []
            assert not (await sched.market_gate("protection")).allowed
            with pytest.raises(BrokerError, match="(?i)read.only"):
                await sched.broker.cancel_order("synthetic-read-only-probe")
            assert not gateway.orders and not gateway.exercise_requests
            assert broker_epoch.read(sched.store).account_fp is None
            assert not world.net.requests(service="alpaca")
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_native_broker_stock_entry_needs_a_live_quote_feed_proof(world, monkeypatch):
    """Cutover keeps PriceService (Alpaca) stock quotes: a new stock buy needs a fresh
    regular-hours probe quote; no proof pauses stock entries only, with one alert."""
    from stock_agent import scheduler as sched_mod

    async def check():
        world.clock.set_et(2026, 11, 24, 10, 15)
        world.price("SPY", 500.0)
        sched, gateway = _make(ready=True, writable=True)
        try:
            await sched.startup()
            monkeypatch.setattr(sched, "_stock_research_data_ready", lambda: True)  # separate gate
            sched._normalised = True
            assert (await sched.market_gate("entry")).allowed

            world.alpaca.fail("/v2/stocks/snapshots", "5xx", times=None)
            monkeypatch.setattr(sched_mod, "QUOTE_FEED_PROBE_TTL_S", 0.0, raising=False)
            for _ in range(2):
                denied = await sched.market_gate("entry")
                assert not denied.allowed and "stock quote feed not live" in denied.reason
            assert sum("Stock quote feed not live" in row.event.title for row in sched.alerts.outbox) == 1
            assert (await sched.market_gate("exit")).allowed
            assert (await sched.market_gate("protection")).allowed
            assert (await sched._option_order_gate("entry")).allowed

            world.alpaca.clear_faults()
            assert (await sched.market_gate("entry")).allowed
        finally:
            await sched._cleanup()

    asyncio.run(check())
