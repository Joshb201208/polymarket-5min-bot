"""A real broker-proved equity fill schedules, but never waits for, desk stress."""

import asyncio
from unittest.mock import Mock

from stock_agent.ledger import IntentStatus
from stock_agent.scheduler import StockAgentScheduler
from tests.options_support import main_config
from tests.exec_helpers import enqueue


def test_real_stock_fill_schedules_stress_on_refreshed_broker_inventory(world, monkeypatch):
    async def check():
        world.clock.set_et(2026, 11, 23, 10, 20)
        world.price("ZZZ", 50, spread=.02)
        world.alpaca.shorting_enabled = False
        world.alpaca.configurations["no_shorting"] = True
        sched = StockAgentScheduler(main_config(OPTIONS_DESK_ENABLED=True, OPTIONS_ENGINE_V2=True, OPTIONS_DESK_LEDGER=True,
                                          OPENAI_API_KEY=""))
        try:
            await sched.startup()
            assert (await sched.engine.normalise_step()).state == "done"
            assert await sched._reconcile_scheduler("test clean startup")
            sched._drive_desk_stress(sched.ledger.last_snapshot())  # baseline: no stock
            assert "options-stress" not in sched._job_tasks
            observe = Mock(wraps=sched.risk.desk_stress_status)
            monkeypatch.setattr(sched.risk, "desk_stress_status", observe)

            result = await sched.engine.execute_intent(enqueue(sched.engine, "ZZZ", "buy", ref=50))
            assert result.status is IntentStatus.FILLED and result.filled_qty > 0, result
            assert sched._desk_stress_requested  # real stock execution callback, before the tick reads new inventory
            observe.assert_not_called()
            stops = [o for o in world.alpaca.open_orders("ZZZ") if o.type == "stop" and o.side == "sell"]
            assert len(stops) == 1 and stops[0].qty == result.filled_qty

            sched._drive_desk_stress(sched.ledger.last_snapshot())
            worker = sched._job_tasks["options-stress"]
            sched._drive_desk_stress(sched.ledger.last_snapshot())
            assert sched._job_tasks["options-stress"] is worker
            await worker
            observe.assert_called_once()
            snapshot = observe.call_args.args[0]
            assert snapshot.holding("ZZZ").qty == result.filled_qty
            assert sched.options.last_desk_stress.reason == "broker_stock_fill"
            assert not any("order_class" in (r.json or {}) for r in world.orders_sent() if r.method == "POST")
        finally:
            await sched._cleanup()

    asyncio.run(check())
