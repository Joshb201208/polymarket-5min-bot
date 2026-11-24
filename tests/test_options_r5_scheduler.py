"""Options protection keeps the whole regular window without changing stock gates."""

import asyncio

from stock_agent.scheduler import StockAgentScheduler
from tests.options_support import main_config


def test_real_boot_options_exits_run_at_regular_open_without_relaxing_stock_gate(world):
    async def check():
        world.clock.set_et(2026, 11, 27, 9, 30)
        config = main_config(OPTIONS_DESK_ENABLED=True, OPTIONS_ENGINE_V2=True, OPTIONS_MODE="close_only")
        sched = StockAgentScheduler(config)
        try:
            await sched.startup()
            assert (await sched._option_order_gate("exit")).allowed
            assert not (await sched.market_gate("exit")).allowed
            assert not (await sched._option_order_gate("entry")).allowed
            world.clock.set_et(2026, 11, 27, 13, 0)
            assert not (await sched._option_order_gate("exit")).allowed
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())
