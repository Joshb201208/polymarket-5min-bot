"""The scheduler only requests recovery after fresh clean startup reads."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from stock_agent import scheduler
from stock_agent.options_book import ReconcileReport


@pytest.mark.parametrize(("option_report", "stock_clean", "should_recover"), [
    (ReconcileReport(), True, True),
    (ReconcileReport(), False, False),
    (ReconcileReport(unknown=["structure"]), True, False),
    (ReconcileReport(deliveries=[{"structure_id": "assigned"}]), True, False),
])
def test_startup_requests_recovery_only_after_both_broker_reads(world, option_report, stock_clean, should_recover):
    async def check():
        world.clock.set_et(2026, 11, 27, 10, 5)
        sched = world.scheduler()
        original_stock_reconcile = sched._reconcile_scheduler

        async def stock_reconcile(reason):
            await original_stock_reconcile(reason)
            if not stock_clean:
                sched._reconciled = False

        sched._reconcile_scheduler = stock_reconcile
        sched.options.reconcile = AsyncMock(return_value=option_report)
        recover = AsyncMock(side_effect=RuntimeError("synthetic recovery failure"))
        sched._desk_provider = SimpleNamespace(
            probe=AsyncMock(), context=SimpleNamespace(recover_missed_close=recover),
        )
        try:
            await sched.startup()
            assert sched._state_ready
            scheduled = sched._job_tasks.get("options-missed-close-startup")
            if should_recover:
                assert scheduled is not None
                await scheduled
                recover.assert_awaited_once_with(scheduler._now_utc(), snapshot=sched.ledger.last_snapshot())
                assert sched._reconciled  # Nonfatal even when the recovery provider raises.
            else:
                assert scheduled is None
                recover.assert_not_awaited()
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


@pytest.mark.parametrize(("line", "expected"), [
    ("session close missed, gap booked on 2026-11-27", "session close missed, gap booked on 2026-11-27"),
    ("session close missed, gap booked on 2026-11-31", None),
    ("session close missed, gap booked on 2026-11-27\nother data", None),
])
def test_only_the_canonical_ledger_note_reaches_reporting(line, expected):
    sched = SimpleNamespace(_desk_provider=SimpleNamespace(context=SimpleNamespace(last_recovery_line=lambda: line)))
    assert scheduler._options_recovery_line(sched) == expected


def test_real_boot_requests_missed_close_recovery_through_the_real_provider(world):
    """Strict boot gate: Config as __main__ builds it + StockAgentScheduler.__init__, the
    real DeskContextService; only its recovery method is spied (and still runs)."""
    from stock_agent.options_desk_context import DeskContextService
    from stock_agent.scheduler import StockAgentScheduler
    from tests.options_support import main_config

    async def check():
        world.clock.set_et(2026, 11, 27, 10, 5)
        sched = StockAgentScheduler(main_config(OPTIONS_DESK_ENABLED=True, OPTIONS_ENGINE_V2=True,
                                                OPTIONS_DESK_LEDGER=True, OPENAI_API_KEY=""))
        context = sched._desk_provider.context
        assert isinstance(context, DeskContextService)
        real, calls = context.recover_missed_close, []

        async def spy(*args, **kwargs):
            calls.append((args, kwargs))
            return await real(*args, **kwargs)

        context.recover_missed_close = spy
        try:
            await sched.startup()
            assert sched._state_ready and sched._reconciled
            scheduled = sched._job_tasks.get("options-missed-close-startup")
            assert scheduled is not None
            await scheduled
            assert len(calls) == 1 and calls[0][1]["snapshot"] is sched.ledger.last_snapshot()
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())
