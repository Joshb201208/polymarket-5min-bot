"""Real production scheduler boot with synthetic provider transports only."""

import asyncio

from stock_agent.config import Config
from stock_agent.options_book import KvOptionsStore
from stock_agent.options_desk_context import DeskContextService
from stock_agent.options_families import Family
from stock_agent.options_ledger import OptionsLedger
from stock_agent.options_snapshot_service import OptionsSnapshotService
from stock_agent.scheduler import StockAgentScheduler


def test_real_boot_binds_providers_and_warns_once_for_missing_optional_keys(world):
    async def check():
        world.clock.set_et(2026, 11, 27, 10, 5)
        conf = Config(OPTIONS_DESK_ENABLED=True, OPTIONS_ENGINE_V2=True, OPTIONS_DESK_LEDGER=True,
                      OPTIONS_EXEC_V2=True, ORATS_ENABLED=True, ORATS_API_TOKEN="", UNUSUAL_WHALES_ENABLED=True,
                      UNUSUAL_WHALES_API_KEY="", OPENAI_API_KEY="")
        sched = StockAgentScheduler(conf)
        provider = sched._desk_provider
        assert isinstance(provider.context, DeskContextService)
        assert isinstance(provider.snapshot, OptionsSnapshotService)
        assert isinstance(sched.options_ledger, OptionsLedger)
        assert sched.options_store.ledger is sched.options_ledger
        assert sched.options._desk.context == provider.context.context
        assert sched.options._desk.prepare == provider.context.prepare
        assert sched._desk_ideas == provider.funnel.ideas
        try:
            await sched.startup()
            await sched._job_tasks["options-provider-startup"]
            sched.options_ledger.set_family_stage("put_credit_spread", "paused", "synthetic", {})
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "paused"
            await provider.probe()
            events = [item.event for item in sched.alerts.outbox]
            for title in ("ORATS credential is not configured", "Unusual Whales credential is not configured"):
                assert sum(ev.title == title for ev in events) == 1
            states = sched.health.get_input_health()
            for vendor, capability in (("orats", "tier"), ("unusual_whales", "flow")):
                status = next(s for s in states.values() if s.provider == vendor and s.capability == capability)
                assert status.latched_reason == "missing_key"
                assert not status.required_for_trading
            assert sched._state_ready and sched._reconciled
            assert (await sched._option_order_gate("exit")).allowed
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_real_legacy_boot_uses_plain_options_store(world):
    async def check():
        world.clock.set_et(2026, 11, 27, 10, 5)
        sched = StockAgentScheduler(Config(OPTIONS_DESK_LEDGER=False))
        try:
            await sched.startup()
            assert sched.options_ledger is None
            assert isinstance(sched.options_store, KvOptionsStore)
            assert sched._desk_provider is None
            assert "options-provider-startup" not in sched._job_tasks
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())
