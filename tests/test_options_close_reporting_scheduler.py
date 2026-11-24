"""Verify gated options close reporting through the scheduler's actual outbox."""

import asyncio
from unittest.mock import Mock

import pytest

from stock_agent.scheduler import StockAgentScheduler
from tests.options_support import main_config


@pytest.mark.parametrize(("enabled", "day", "weekly"), [
    (False, 27, False), (True, 25, False), (True, 27, True),
])
def test_options_close_reports_route_and_dedupe(world, enabled, day, weekly, monkeypatch):
    async def check():
        # Friday after Thanksgiving is an early close. Wednesday is a normal non-week-end session.
        world.clock.set_et(2026, 11, day, 16, 20)
        sched = StockAgentScheduler(main_config(OPTIONS_ENGINE_V2=enabled, OPTIONS_DESK_ENABLED=enabled,
                                                OPTIONS_DESK_LEDGER=enabled, OPENAI_API_KEY=""))
        assert (sched.options_ledger is not None) is enabled and (sched._desk_provider is not None) is enabled
        sched.discord.channels["options_desk"] = "synthetic-options-desk"
        batch, overflow = Mock(), Mock()
        monkeypatch.setattr(sched.alerts, "flush_options_card_batch", batch)
        monkeypatch.setattr(sched.alerts, "flush_blocked_option_overflow", overflow)
        sched.store.open()
        try:
            await sched._send_daily_summary()
            await sched._send_daily_summary()
            assert any("Daily Close Summary" in message for message in world.discord.texts())
            desk = [msg for msg in world.discord.messages if msg["channel"] == "synthetic-options-desk"]
            titles = [emb["title"] for msg in desk for emb in msg["embeds"]]
            assert sum("Daily Options Desk Brief" in title for title in titles) == int(enabled)
            assert sum("Weekly Options Per-Family Scorecard" in title for title in titles) == int(weekly)
            expected = 2 if enabled else 0
            assert batch.call_count == overflow.call_count == expected
            if enabled:
                assert batch.call_args.kwargs == {"force": True}
            world.assert_no_orders()
        finally:
            await sched.http.aclose()
            sched.store.close()

    asyncio.run(check())
