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
