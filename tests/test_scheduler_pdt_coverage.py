"""The scheduler hook of the PDT session-close reconciliation (lead PDT ruling P1 hook
rules, 29 Dec 2026; review H1-H5, 30 Dec 2026). Synthetic times only; the hook itself, on a
stub scheduler."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N

import pytest

from stock_agent import scheduler as sched
from stock_agent.ledger import JobStatus
from stock_agent.scheduler import MAX_JOB_ATTEMPTS, StockAgentScheduler

CLOSE = datetime(2027, 3, 2, 21, 0, tzinfo=timezone.utc)            # Tue 2 Mar 2027, 16:00 New York
AFTER = "after_close"
PRE = "pre_close"
NONE = "none"


def at(minutes):
    return CLOSE + timedelta(minutes=minutes)


class Clock:
    def __init__(self, t):
        self.at = t

    def __call__(self):
        return self.at


class Ledger:
    """Today's close reporting already final unless a test says otherwise."""

    def __init__(self):
        self.rows = {"drawdown_close": N(status=JobStatus.DONE, attempts=1),
                     "daily_summary": N(status=JobStatus.DONE, attempts=1)}

    def job_status(self, name, key):
        return self.rows.get(name)


def _sched(monkeypatch, t, results, *, live=True, session=True, calls=None, stamped=False):
    clock = Clock(t)
    monkeypatch.setattr(sched, "_now_utc", clock)
    calls = [] if calls is None else calls

    async def reconcile(*, stop):
        calls.append(clock.at)
        out = results.pop(0) if results else AFTER
        if isinstance(out, BaseException):
            raise out
        if callable(out):
            return await out(stop)
        return out
    s = object.__new__(StockAgentScheduler)
    s._job_tasks = {}
    s._shutdown = False
    s._order_task = s._options_task = None
    s.engine = N(_in_flight=set(), _busy=False)
    s.ledger = Ledger()
    s.calendar = N(session_on=lambda d: N(closes_at=CLOSE.astimezone(sched.ET)) if d == CLOSE.date() else None)
    s._daily_summary_sent_today = None
    s.broker = N(capabilities=N(session_recovery=session), settings=N(allow_live=live),
                 reconcile_session_close=reconcile, session_close_stamped=lambda day: stamped)

    async def alert(*a, **k):
        raise AssertionError("no job-write alert expected")
    s._alert = alert
    return s, clock, calls


async def _tick(s):
    s._drive_pdt_coverage()
    task = s._job_tasks.get("pdt-coverage")
    if task is not None:
        await asyncio.wait({task})
    await s._collect_finished_jobs()
    assert "pdt-coverage" not in s._job_tasks


def _run(coro):
    return asyncio.run(coro)


def test_it_succeeds_once_after_close_plus_ten_minutes_and_then_stops_calling(monkeypatch):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(-1), [AFTER])
        for m in (-1, 1, 9):                                    # H3: not before close + 10 min
            clock.at = at(m) if m < 9 else at(9) + timedelta(seconds=59)
            await _tick(s)
        assert calls == []
        for m in (10, 11):
            clock.at = at(m)
            await _tick(s)
        assert calls == [at(10)] and s._pdt_covered == CLOSE.date()
    _run(go())


@pytest.mark.parametrize("failure", [NONE, RuntimeError("synthetic"), asyncio.TimeoutError()])
def test_a_failure_is_retried_next_tick_and_warned_once_without_figures(monkeypatch, caplog, failure):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [failure, failure, AFTER])
        with caplog.at_level(logging.WARNING, logger=sched.logger.name):
            for m in (10, 11, 12, 13):
                clock.at = at(m)
                await _tick(s)
        assert len(calls) == 3
        warned = [r for r in caplog.records if "PDT session-close" in r.getMessage()]
        assert len(warned) == 1 and warned[0].levelno == logging.WARNING
        assert not any(ch.isdigit() for ch in warned[0].getMessage())          # no figures
    _run(go())


def test_h4_a_pre_close_stamp_is_not_covered_and_retries_until_a_post_close_stamp(monkeypatch):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [PRE, PRE, AFTER])
        for m in (10, 11):
            clock.at = at(m)
            await _tick(s)
            assert getattr(s, "_pdt_covered", None) is None
        for m in (12, 13):
            clock.at = at(m)
            await _tick(s)
        assert len(calls) == 3 and s._pdt_covered == CLOSE.date()
    _run(go())


def test_h1_no_outer_timeout_can_cancel_a_request_mid_flight(monkeypatch):
    """The hook adds no deadline of its own: a slow attempt (every read inside is bounded by
    the client's request_timeout) is never cancelled by the hook, and no second one starts."""
    async def go():
        ev = asyncio.Event()
        seen = []

        async def slow(stop):
            try:
                await ev.wait()
            except asyncio.CancelledError:
                seen.append("cancelled")
                raise
            return AFTER
        s, clock, calls = _sched(monkeypatch, at(10), [slow])
        s._drive_pdt_coverage()
        task = s._job_tasks["pdt-coverage"]
        await asyncio.sleep(0.3)
        for m in (11, 12):
            clock.at = at(m)
            s._drive_pdt_coverage()
            await asyncio.sleep(0)
        assert not task.done() and seen == [] and len(calls) == 1
        ev.set()
        await asyncio.wait({task})
        assert seen == [] and task.result() is None and s._pdt_covered == CLOSE.date()
    assert not hasattr(StockAgentScheduler, "PDT_COVERAGE_TIMEOUT_S")
    assert "wait_for" not in inspect.getsource(StockAgentScheduler._pdt_coverage)
    _run(go())


def test_h1_no_start_after_shutdown_and_an_in_flight_one_stops_at_its_next_read(monkeypatch):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])
        s._shutdown = True
        await _tick(s)
        assert calls == []
        s._shutdown = False
        ev, stops = asyncio.Event(), []

        async def reads(stop):
            await ev.wait()                       # one read in flight
            stops.append(stop())                  # the client checks it before its next read
            return NONE if stop() else AFTER
        s.broker.reconcile_session_close = lambda *, stop: reads(stop)
        s._drive_pdt_coverage()
        task = s._job_tasks["pdt-coverage"]
        await asyncio.sleep(0)
        s._shutdown = True
        ev.set()
        await asyncio.wait({task})
        assert stops == [True] and not task.cancelled() and getattr(s, "_pdt_covered", None) is None
    _run(go())


def test_h1_cleanup_never_cancels_the_coverage_task_and_drains_it_as_active_work():
    src = inspect.getsource(StockAgentScheduler._cleanup)
    assert 'name not in {"options", "pdt-coverage"}' in src
    assert 'self._job_tasks.get("pdt-coverage")' in src[src.index("active = "):src.index("all_tasks")]


@pytest.mark.parametrize("busy", ["order_task", "options_task", "in_flight", "engine_busy", "engine_unknown"])
def test_h2_not_started_while_protective_work_is_in_flight_or_queued(monkeypatch, busy):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])
        hold = asyncio.Event()
        pending = asyncio.ensure_future(hold.wait())
        if busy == "order_task":
            s._order_task = pending
        elif busy == "options_task":
            s._options_task = pending
        elif busy == "in_flight":
            s.engine._in_flight = {"sa-exit"}
        elif busy == "engine_busy":
            s.engine._busy = True
        else:
            s.engine = N()
        await _tick(s)
        assert calls == []
        hold.set()
        await pending
        s._order_task = s._options_task = None
        s.engine = N(_in_flight=set(), _busy=False)
        await _tick(s)
        assert len(calls) == 1
    _run(go())


@pytest.mark.parametrize("owed", ["drawdown_running", "summary_running", "drawdown_retry", "summary_absent",
                                  "ledger_unreadable"])
def test_h3_not_started_while_close_reporting_is_running_or_owed(monkeypatch, owed):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])
        hold = asyncio.Event()
        pending = asyncio.ensure_future(hold.wait())
        if owed == "drawdown_running":
            s._job_tasks["drawdown_close"] = pending
        elif owed == "summary_running":
            s._job_tasks["daily_summary"] = pending
        elif owed == "drawdown_retry":
            s.ledger.rows["drawdown_close"] = N(status=JobStatus.FAILED, attempts=1)
        elif owed == "summary_absent":
            del s.ledger.rows["daily_summary"]
        else:
            s.ledger = None
        s._drive_pdt_coverage()
        assert calls == [] and "pdt-coverage" not in s._job_tasks
        hold.set()
        await pending
        s._job_tasks.clear()
        s.ledger = Ledger()
        if owed == "drawdown_retry":
            s.ledger.rows["drawdown_close"] = N(status=JobStatus.FAILED, attempts=MAX_JOB_ATTEMPTS)
        await _tick(s)
        assert len(calls) == 1
    _run(go())


@pytest.mark.parametrize("stamped,runs", [(True, 0), (False, 1), (None, 1)])
def test_h5_an_existing_after_close_stamp_after_a_restart_is_not_rerun(monkeypatch, stamped, runs):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [], stamped=stamped)
        await _tick(s)
        await _tick(s)
        assert len(calls) == runs and s._pdt_covered == CLOSE.date()
    _run(go())


def test_a_date_roll_never_marks_the_old_session_and_the_new_one_waits_for_its_close(monkeypatch):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])

        async def rolls(stop):
            clock.at = datetime(2027, 3, 3, 5, 1, tzinfo=timezone.utc)     # 00:01 New York, next date
            return AFTER
        s.broker.reconcile_session_close = _counting(calls, rolls)
        await _tick(s)
        assert getattr(s, "_pdt_covered", None) is None                    # not marked covered
        clock.at = datetime(2027, 3, 3, 15, 0, tzinfo=timezone.utc)        # next day, before its close
        await _tick(s)
        assert len(calls) == 1
    _run(go())


def _counting(calls, fn):
    async def wrapped(*, stop):
        calls.append(None)
        return await fn(stop)
    return wrapped


@pytest.mark.parametrize("live,session", [(False, True), (None, True), (True, False)])
def test_paper_or_a_non_session_broker_is_never_called(monkeypatch, live, session):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [], live=live, session=session)
        await _tick(s)
        assert calls == []
    _run(go())


def test_a_closed_day_is_skipped_quietly(monkeypatch, caplog):
    async def go():
        s, clock, calls = _sched(monkeypatch, datetime(2027, 3, 6, 22, tzinfo=timezone.utc), [])    # Saturday
        with caplog.at_level(logging.WARNING, logger=sched.logger.name):
            await _tick(s)
        assert calls == [] and not caplog.records
    _run(go())


def test_a_date_outside_the_calendar_warns_once_through_the_outer_guard(monkeypatch, caplog):
    """The real path: calendar._hours raises BrokerError outside its reviewed coverage."""
    async def go():
        s, clock, calls = _sched(monkeypatch, datetime(2031, 3, 4, 22, tzinfo=timezone.utc), [])
        with caplog.at_level(logging.WARNING, logger=sched.logger.name):
            await _tick(s)
            await _tick(s)
        warned = [r.getMessage() for r in caplog.records if "PDT session-close" in r.getMessage()]
        assert calls == [] and len(warned) == 1 and "(BrokerError)" in warned[0]
    _run(go())


def test_an_exception_inside_the_hook_does_not_break_the_tick(monkeypatch, caplog):
    class Boom:
        @property
        def capabilities(self):
            return N(session_recovery=True)

        @property
        def settings(self):
            raise RuntimeError("synthetic")

        async def reconcile_session_close(self, *, stop):
            raise AssertionError("never reached")

    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])
        s.broker = Boom()
        with caplog.at_level(logging.WARNING, logger=sched.logger.name):
            s._drive_pdt_coverage()                                         # does not raise
        assert s._job_tasks == {} and any("PDT session-close" in r.getMessage() for r in caplog.records)
    _run(go())


def test_the_tick_starts_it_after_the_protection_lane_and_close_reporting_and_never_awaits_it():
    src = inspect.getsource(StockAgentScheduler._tick)
    lane, hook = src.index("await self._drive_order_lane(now_et)"), src.index("self._drive_pdt_coverage()")
    assert src.index("await self._monitor_probe_stops()") < lane < hook
    assert src.index('("daily_summary", self._summary_ready') < src.index("self._schedule_job(name, key") < hook
    assert "await self._drive_pdt_coverage" not in src


# ------------------------------------------------------------------ review J1/J3 (30 Dec 2026)


def _with_protection_lane(s):
    """The real _drive_order_lane on the stub: after the close it creates a fresh
    protection task EVERY tick (the healthy cadence)."""
    s._broker_session_block = lambda require_app_sync=False: None
    s._session_protection_key = lambda now: None
    s._broker_protection_key = None
    s._last_reconcile_at = CLOSE
    s._should_monitor = lambda now: True
    s.cycles = 0

    async def cycle():
        s.cycles += 1
        await asyncio.sleep(0)                      # the protective reads
    s._run_execution_cycle = cycle


async def _real_ticks(s, clock, n):
    for i in range(n):
        clock.at = at(10 + i)
        await s._drive_order_lane(clock.at.astimezone(sched.ET))
        s._drive_pdt_coverage()                     # the end-of-tick call
        await asyncio.sleep(0.01)                   # the tick's sleep (scaled)
        await s._collect_finished_jobs()


def test_j1_with_a_protection_task_every_tick_the_attempt_starts_after_it_and_completes(monkeypatch):
    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])
        _with_protection_lane(s)
        await _real_ticks(s, clock, 4)
        assert s.cycles == 4                        # protection never skipped or delayed
        assert len(calls) == 1 and s._pdt_covered == CLOSE.date()
    _run(go())


def test_j1_control_the_old_placement_alone_never_starts_in_a_healthy_bot(monkeypatch):
    monkeypatch.setattr(StockAgentScheduler, "_pdt_after_protection", lambda self, task: None)

    async def go():
        s, clock, calls = _sched(monkeypatch, at(10), [])
        _with_protection_lane(s)
        await _real_ticks(s, clock, 4)
        assert s.cycles == 4 and calls == []
    _run(go())


def test_j3_protective_work_pending_between_requests_abandons_the_attempt(monkeypatch):
    async def go():
        seen = []

        async def two_requests(stop):
            seen.append(stop())                     # before the first request: nothing pending
            s._order_task = asyncio.ensure_future(asyncio.sleep(0))   # a new protection task
            seen.append(stop())                     # before the next request
            return NONE if seen[-1] else AFTER
        s, clock, calls = _sched(monkeypatch, at(10), [two_requests, AFTER])
        await _tick(s)
        assert seen == [False, True] and getattr(s, "_pdt_covered", None) is None
        await s._order_task
        clock.at = at(11)
        await _tick(s)
        assert len(calls) == 2 and s._pdt_covered == CLOSE.date()
    _run(go())
