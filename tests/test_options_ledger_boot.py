"""Slice D boot wiring through the real scheduler: with OPTIONS_DESK_LEDGER on, the one
OptionsLedger built at construction reaches the manager's book store, the desk's family
stages and both ReportBuilder sites (daily summary, morning brief).  Flag off: none."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from stock_agent import reporting
from stock_agent.config import Config
from stock_agent.options_book import KvOptionsStore
from stock_agent.options_ledger import OptionsLedger
from stock_agent.options_ledger_book import LedgerBookStore
from stock_agent.options_families import Family
from stock_agent.scheduler import StockAgentScheduler
from tests.fakes.world import FakeWorld


def _sched(tmp_path: Path, on: bool) -> StockAgentScheduler:
    cfg = Config()
    cfg.DATA_DIR = tmp_path
    cfg.DISCORD_BOT_TOKEN = "test-discord"
    cfg.TELEGRAM_BOT_TOKEN = ""
    cfg.TELEGRAM_CHAT_ID = ""
    if on:
        cfg.OPTIONS_DESK_LEDGER = True
    return StockAgentScheduler(cfg)


def _capture_builders(monkeypatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    real = reporting.ReportBuilder.__init__

    def init(self, *a, **kw):
        seen.append(kw)
        real(self, *a, **kw)
    monkeypatch.setattr(reporting.ReportBuilder, "__init__", init)
    return seen


@pytest.mark.parametrize("on", [True, False])
def test_one_ledger_reaches_manager_stages_and_both_report_builders(world: FakeWorld, tmp_path, monkeypatch, on):
    world.clock.set_et(2026, 11, 27, 16, 10)
    seen = _capture_builders(monkeypatch)

    async def run() -> None:
        sched = _sched(tmp_path, on)
        sched.store.open()
        try:
            led = sched.options_ledger
            if on:
                assert isinstance(led, OptionsLedger) and isinstance(sched.options_store, LedgerBookStore)
                assert sched.options_store.ledger is led
                led.set_family_stage("long_call", "active", "test", {"why": "synthetic"})
                assert sched._option_family_stage(Family("long_call")) == "active"
            else:
                assert led is None and type(sched.options_store) is KvOptionsStore
                assert not any(owner == "options" for owner, _ in sched.store._migrations)
            await sched._send_morning_brief()
            await sched._send_daily_summary()
        finally:
            await sched.http.aclose()
            sched.store.close()
        assert len(seen) >= 2
        assert all(kw.get("options_ledger") is led for kw in seen)
        assert all(kw.get("options_store") is sched.options_store for kw in seen)

    asyncio.run(run())
