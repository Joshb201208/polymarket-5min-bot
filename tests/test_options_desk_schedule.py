"""Offline tests of scheduler dispatch, not trading or provider contracts."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from stock_agent import options_desk_schedule as desk
from stock_agent import scheduler
from stock_agent.execution import ExecutionEngine
from stock_agent.market_calendar import GateDecision

ET = ZoneInfo("America/New_York")
START = datetime(2026, 11, 27, 9, 45, tzinfo=ET)
END = START.replace(hour=12, minute=50)


class State:
    def __init__(self):
        self.value = {}

    def risk_state_get(self, key, default):
        return deepcopy(self.value.get(key, default))

    def risk_state_set(self, key, value):
        self.value[key] = deepcopy(value)


def test_schedule_half_day_restart_and_no_late_replay():
    ledger = State()
    schedule = desk.DeskSchedule(ledger)
    assert schedule.claim(START - timedelta(seconds=1), START, END) is None
    initial = schedule.claim(START, START, END)
    assert initial.key.endswith("scheduled:0")
    restarted = desk.DeskSchedule(ledger)
    assert restarted.claim(START + timedelta(seconds=30), START, END) is None
    assert restarted.claim(START + timedelta(minutes=17), START, END) is None
    last = restarted.claim(END - timedelta(minutes=5), START, END)
    assert last.key.endswith("scheduled:12")
    assert restarted.claim(END, START, END) is None


def test_event_cap_persists_and_is_independent_from_scheduled_runs():
    ledger = State()
    now = START + timedelta(minutes=2)
    for i in range(desk.MAX_EVENTS):
        run = desk.DeskSchedule(ledger)
        n = desk.Nomination(f"event:{i}", "uw_flow", "AAA")
        assert run.enqueue(now, n) == "queued"
        assert run.enqueue(now, n) == "already_queued"
        assert run.claim(now, START, END).nominations == (n,)
    run = desk.DeskSchedule(ledger)
    assert run.enqueue(now, desk.Nomination("ninth", "news", "ZZZ")) == "session_scan_cap"
    assert run.claim(START + timedelta(minutes=15), START, END).key.endswith("scheduled:1")
    tomorrow = START + timedelta(days=3, minutes=2)
    assert run.claim(tomorrow, START + timedelta(days=3), END + timedelta(days=3)) is None
    assert run.enqueue(tomorrow, n) == "queued"


def test_stale_nomination_does_not_replay_and_pending_batch_is_bounded():
    run = desk.DeskSchedule(State())
    for i in range(24):
        assert run.enqueue(START, desk.Nomination(f"news:{i}", "news", f"T{i}")) == "queued"
    assert run.enqueue(START, desk.Nomination("full", "news", "ZZZ")) == "session_scan_cap"
    scan = run.claim(START + timedelta(minutes=2), START, END)
    assert len(scan.nominations) == desk.MAX_BATCH
    assert run.enqueue(START + timedelta(minutes=2), desk.Nomination("new", "news", "ZZZ")) == "queued"
    assert run.claim(START + timedelta(minutes=13), START, END) is None
    assert run.claim(START + timedelta(minutes=14), START, END) is None


@pytest.mark.parametrize(("source", "canonical"), [
    ("scan", "orats_scan"), ("market_move", "rescan"), ("research", "equity_research"), ("news", "news"),
])
def test_queue_persists_canonical_source(source, canonical):
    run = desk.DeskSchedule(State())
    now = START + timedelta(minutes=2)
    assert run.enqueue(now, desk.Nomination("e:1", source, "AAA")) == "queued"
    assert run.claim(now, START, END).nominations[0].source == canonical


def test_per_idea_timeout_releases_only_its_symbol(monkeypatch):
    monkeypatch.setattr(desk, "IDEA_TIMEOUT", 0.01)
    run = desk.DeskSchedule(State())

    async def check():
        entered = asyncio.Event()

        async def hang():
            entered.set()
            await asyncio.Event().wait()

        async def ok():
            return "done"

        first = asyncio.create_task(run.evaluate("aaa", hang))
        await entered.wait()
        assert await run.evaluate("AAA", ok) is None
        assert await run.evaluate("BBB", ok) == "done"
        with pytest.raises(TimeoutError):
            await first
        assert await run.evaluate("AAA", ok) == "done"

    asyncio.run(check())


@pytest.mark.parametrize(("source", "canonical"), [("research", "equity_research"), ("news", "news")])
def test_research_and_news_are_handed_off_without_an_inline_scan(tmp_path, source, canonical):
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched.config = SimpleNamespace(OPTIONS_DESK_ENABLED=True, DATA_DIR=tmp_path, OPTIONS_MODE="defined_risk")
    sched._job_tasks = {}
    sched._shutdown = False
    sched._desk_schedule = desk.DeskSchedule(State())
    sched._options_window = lambda time: (START, END)
    sched._options_window_open = lambda time: START <= time < END
    sched._entries_enabled = lambda: True
    sched.options = SimpleNamespace(scan=AsyncMock())
    row = {
        "symbol": "AAA", "direction": "BUY", "story_id": "synthetic-news", "thesis_id": "th-1",
        "raw_conviction": 8, "effective_conviction": 8, "generated_at": START.isoformat(),
        "evidence_ids": [], "source": source,
    }
    acked = []
    jobs = []
    sched.research_store = SimpleNamespace(
        pending_option_ideas=lambda now: [row] if not acked else [],
        acknowledge_options=lambda ids: acked.extend(ids),
    )
    sched._run_desk_scan = AsyncMock()
    callbacks = []

    def schedule(name, key, callback, **kw):
        jobs.append((name, key, kw))
        callbacks.append(callback)

    sched._schedule_job = schedule
    sched._drive_desk_scans(START + timedelta(minutes=2))
    assert acked == ["synthetic-news"]
    assert jobs == [("options", "2026-11-27:event:1", {"timeout": desk.SCAN_TIMEOUT, "replay": False})]
    sched._drive_desk_scans(START + timedelta(minutes=3))
    assert len(jobs) == 1
    sched.options.scan.assert_not_awaited()
    asyncio.run(callbacks[0]())
    assert sched._run_desk_scan.await_args.args[0].nominations == (
        desk.Nomination("research:synthetic-news", canonical, "AAA", "BUY", "synthetic-news"),
    )


def test_option_lane_remains_independent_and_never_pulls_ideas(tmp_path):
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched.config = SimpleNamespace(OPTIONS_DESK_ENABLED=True, DATA_DIR=tmp_path)
    sched._options_task = None
    sched._shutdown = False
    sched.options = SimpleNamespace(monitor=AsyncMock())

    async def check():
        busy = asyncio.create_task(asyncio.Event().wait())
        sched._job_tasks = {"options": busy}
        try:
            await sched._drive_options_monitor(START)
            await sched._options_task
            sched.options.monitor.assert_awaited_once()
            assert not busy.done()
        finally:
            busy.cancel()
            with pytest.raises(asyncio.CancelledError):
                await busy

    asyncio.run(check())


def test_broker_stock_fill_stress_refresh_coalesces_without_losing_a_later_fill():
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched._shutdown = False
    sched._reconciled = True
    sched._desk_stress_requested = False
    sched._desk_stock_quantities = None
    sched._job_tasks = {}

    async def check():
        released = asyncio.Event()

        async def refresh(**kwargs):
            assert kwargs["reason"] == "broker_stock_fill" and kwargs["now"].tzinfo is not None
            await released.wait()

        worker = AsyncMock(side_effect=refresh)
        sched.options = SimpleNamespace(refresh_desk_stress=worker)
        sched._drive_desk_stress(SimpleNamespace(holdings=()))
        assert not sched._job_tasks
        sched._queue_desk_stress()
        sched._queue_desk_stress()
        sched._drive_desk_stress(None)
        first = sched._job_tasks["options-stress"]
        # A broker-side fill is visible in the next reconciled inventory while
        # the first asynchronous refresh is still in flight.
        holdings = (SimpleNamespace(symbol="AAA", qty=1),)
        sched._drive_desk_stress(SimpleNamespace(holdings=holdings))
        assert sched._job_tasks["options-stress"] is first and sched._desk_stress_requested
        released.set()
        await first
        del sched._job_tasks["options-stress"]
        sched._drive_desk_stress(SimpleNamespace(holdings=holdings))
        await sched._job_tasks["options-stress"]
        assert worker.await_count == 2
        assert not sched._desk_stress_requested

    asyncio.run(check())


def test_gate_keeps_regular_exit_window_and_resamples_entry_boundary(tmp_path, monkeypatch):
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched.config = SimpleNamespace(OPTIONS_DESK_ENABLED=True, DATA_DIR=tmp_path)
    now = [START]
    monkeypatch.setattr(scheduler, "_now_et", lambda: now[0])
    sched._options_window_open = lambda time: START <= time < END

    async def gate(purpose, *, rule=None):
        now[0] = END
        return GateDecision(True, purpose)

    sched.market_gate = gate
    assert not asyncio.run(sched._option_order_gate("entry")).allowed
    assert asyncio.run(sched._option_order_gate("exit")).allowed
    now[0] = START
    (tmp_path / desk.FREEZE_NAME).touch()
    assert not asyncio.run(sched._option_order_gate("entry")).allowed
    assert asyncio.run(sched._option_order_gate("exit")).allowed


def test_typed_evaluator_receives_deadline_and_empty_result_blocks_legacy_adapter(monkeypatch):
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    proof = object()  # opaque to the scheduler
    sched.options = SimpleNamespace(evaluate_idea=AsyncMock(return_value="evaluated"), scan=AsyncMock())
    sched._desk_ideas = AsyncMock(return_value=(proof,))
    stamp = START.astimezone(timezone.utc)
    monkeypatch.setattr(scheduler, "_now_utc", lambda: stamp)
    actual = asyncio.run(sched._evaluate_desk_idea(desk.Nomination("flow:1", "uw_flow", "AAA")))
    assert actual == ["evaluated"]
    sched.options.evaluate_idea.assert_awaited_once_with(proof, deadline=stamp + timedelta(seconds=desk.IDEA_TIMEOUT))
    sched.options.scan.assert_not_awaited()
    sched._desk_ideas = AsyncMock(return_value=())
    for source in ("orats_scan", "rescan", "equity_research", "news", "scan", "market_move", "research"):
        assert asyncio.run(sched._evaluate_desk_idea(desk.Nomination("veto", source, "AAA", "BUY"))) is None
    sched.options.scan.assert_not_awaited()
    assert sched.options.evaluate_idea.await_count == 1

    sched._desk_ideas = None
    asyncio.run(sched._evaluate_desk_idea(desk.Nomination("research:1", "equity_research", "AAA", "BUY", "story")))
    _, kwargs = sched.options.scan.await_args
    assert kwargs["candidates"][0].story_id == "story"
    assert kwargs["candidates"][0].source == "research"


def test_scheduled_and_market_move_scans_use_typed_sources(tmp_path, monkeypatch):
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched.config = SimpleNamespace(OPTIONS_DESK_ENABLED=True, OPTIONS_MODE="defined_risk", DATA_DIR=tmp_path)
    sched.options = SimpleNamespace(evaluate_idea=AsyncMock(), scan=AsyncMock())
    sched._desk_schedule = desk.DeskSchedule(State())
    sched._desk_ideas = AsyncMock(return_value=())
    sched._shutdown = False
    sched._options_window_open = lambda now: START <= now < END
    sched._option_order_gate = AsyncMock(return_value=GateDecision(True, "open"))
    sched._option_universe = lambda: ["AAA"]
    now = START + timedelta(minutes=2)
    monkeypatch.setattr(scheduler, "_now_et", lambda: now)
    asyncio.run(sched._run_desk_scan(desk.Scan("scheduled")))
    assert sched._desk_ideas.await_args.args[0].source == "orats_scan"
    assert sched.request_options_rescan("move:1", now) == "queued"
    event_scan = sched._desk_schedule.claim(now, START, END)
    assert event_scan.nominations[0].source == "rescan"
    asyncio.run(sched._run_desk_scan(event_scan))
    assert sched._desk_ideas.await_args.args[0].source == "rescan"
    sched.options.scan.assert_not_awaited()


def test_stock_buy_capital_defers_instead_of_waiting_for_hung_options():
    engine = ExecutionEngine.__new__(ExecutionEngine)
    lock = desk.CapitalLock()

    async def check():
        await lock.acquire()
        async with asyncio.timeout(1):
            async with engine._buy_capital(lock) as acquired:
                assert not acquired
                assert lock.locked()
        lock.release()
        assert lock.generation == 1
        async with engine._buy_capital(lock) as acquired:
            assert acquired
            assert lock.generation == 1
        assert lock.generation == 2 and not lock.locked()

    asyncio.run(check())
