"""Booted scheduler proof cadence using hand-written broker lifecycle evidence."""

import asyncio
from unittest.mock import AsyncMock

from stock_agent.execution import ProtectionReport
from tests.test_ibkr_boot_scheduler import _make


def test_prove_stops_at_each_session_open_and_after_clean_reconnect(world, monkeypatch):
    async def check():
        monkeypatch.setenv("STOCK_DATA_DIR", str(world.data_dir))
        world.clock.set_et(2026, 11, 25, 9, 29, 59)
        sched, gateway = _make(ready=True, writable=True)
        try:
            await sched.startup()
            verify = AsyncMock(return_value=ProtectionReport())
            monkeypatch.setattr(sched.engine, "verify_protection", verify)
            monkeypatch.setattr(sched, "_run_market_monitoring", AsyncMock())
            monkeypatch.setattr(sched, "_queue_delivery_trims", AsyncMock())

            async def tick():
                await sched._drive_order_lane(world.clock.now_et())
                if sched._order_task is not None:
                    await sched._order_task

            await tick()
            verify.assert_not_awaited()

            world.clock.advance(seconds=1)
            await tick()
            assert verify.await_count == 1
            await tick()
            assert verify.await_count == 1

            # A new socket generation cannot verify or push stops until the
            # stock book has been proved on that connection.
            gateway.connection_generation += 1
            await tick()
            assert verify.await_count == 1
            await sched._sync_session_broker("new synthetic connection")
            verify.side_effect = [ProtectionReport(errors=["synthetic read failed"]), ProtectionReport()]
            await tick()
            assert verify.await_count == 2
            await tick()
            assert verify.await_count == 3  # unsuccessful proof stayed due
            await tick()
            assert verify.await_count == 3

            # Thanksgiving intervenes; the next session is a Friday half-day.
            verify.side_effect = None
            world.clock.set_et(2026, 11, 27, 9, 30)
            await sched.calendar.refresh()
            await tick()
            assert verify.await_count == 4
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())
