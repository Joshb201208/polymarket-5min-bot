from __future__ import annotations

import ast
import asyncio
import json
import socket
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import stock_agent.research_pipeline as rp_mod
import stock_agent.research_store as rs_mod
import stock_agent.scheduler as sched_mod
from stock_agent.analyst import Analyst
from stock_agent.config import Config
from stock_agent.journal import Journal
from stock_agent.ledger import (
    BookSnapshot,
    Holding,
    IntentStatus,
    JobStatus,
    Ledger,
    NewIntent,
    PositionMeta,
    ThesisRole,
)
from stock_agent.llm_client import LLMClient
from stock_agent.market_calendar import MarketSource, MarketState, MarketStatus, Session
from stock_agent.research_focus import FocusItem
from stock_agent.research_gate import ResearchGate
from stock_agent.research_pipeline import (
    JobOutcome,
    NewsEvent,
    OptionIdea,
    ResearchPipeline,
    SecurityInputs,
)
from stock_agent.research_schemas import Direction, Evidence
from stock_agent.research_shadow import run_shadow_research
from stock_agent.research_sources import ResearchSources
from stock_agent.research_store import ResearchStore
from stock_agent.state_store import StateStore

NEWS_LOCK_WAIT_TIMEOUT_SECONDS = getattr(rp_mod, "NEWS_LOCK_WAIT_TIMEOUT_SECONDS", 150)
NEWS_WORK_TIMEOUT_SECONDS = getattr(rp_mod, "NEWS_WORK_TIMEOUT_SECONDS", 150)
NEWS_CONFIRM_MIN_REMAINING_SECONDS = getattr(rp_mod, "NEWS_CONFIRM_MIN_REMAINING_SECONDS", 35)
WorkClaim = getattr(rs_mod, "WorkClaim", None)
ConfirmationClaim = getattr(rs_mod, "ConfirmationClaim", None)

ET = sched_mod.ET
REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeLoopClock:
    """Drives real asyncio.timeout(150) / loop.time() and UTC/ET wall clocks without wall sleep."""

    def __init__(self, loop: asyncio.AbstractEventLoop, start_et: datetime):
        self.loop = loop
        self._orig_time = loop.time
        self._base_mono = self._orig_time()
        self.mono_offset = 0.0
        self.now_et = start_et.astimezone(ET)
        loop.time = self.time

    def time(self) -> float:
        return self._base_mono + self.mono_offset

    def now_utc(self) -> datetime:
        return self.now_et.astimezone(UTC)

    async def advance(self, seconds: float) -> None:
        target = self.time() + seconds
        while True:
            due = [
                h._when for h in getattr(self.loop, "_scheduled", ())
                if not h.cancelled() and h._when <= target
            ]
            if not due:
                break
            nxt = max(self.time(), min(due))
            delta = nxt - self.time()
            if delta > 0:
                self.mono_offset += delta
                self.now_et = self.now_et + timedelta(seconds=delta)
            for _ in range(4):
                await asyncio.sleep(0)
        rem = target - self.time()
        if rem > 0:
            self.mono_offset += rem
            self.now_et = self.now_et + timedelta(seconds=rem)
        for _ in range(4):
            await asyncio.sleep(0)


async def await_done(task: asyncio.Task):
    for _ in range(4):
        if task.done():
            return await task
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise AssertionError("ResearchPipeline.run('news') did not enforce 150s own-work timeout")


class OfflineCalendar:
    def __init__(self, now_et: datetime, *, open_market: bool = True):
        day = now_et.date()
        self.session = Session(
            day,
            datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET),
            datetime(day.year, day.month, day.day, 16, 0, tzinfo=ET),
        )
        next_day = day + timedelta(days=1)
        self.next_sess = Session(
            next_day,
            datetime(next_day.year, next_day.month, next_day.day, 9, 30, tzinfo=ET),
            datetime(next_day.year, next_day.month, next_day.day, 16, 0, tzinfo=ET),
        )
        self.state = MarketState(
            MarketStatus.OPEN if open_market else MarketStatus.CLOSED,
            MarketSource.LIVE,
            self.session,
        )

    async def refresh(self, force: bool = False):
        return self.state

    def current_state(self):
        return self.state

    def session_on(self, day):
        if day == self.session.date:
            return self.session
        if day == self.next_sess.date:
            return self.next_sess
        return Session(
            day,
            datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET),
            datetime(day.year, day.month, day.day, 16, 0, tzinfo=ET),
        )

    def next_session(self, after_day):
        if after_day < self.session.date:
            return self.session
        return self.next_sess

    def previous_session(self, before_day):
        prev = before_day - timedelta(days=1)
        return self.session_on(prev)

    def is_open(self, now=None) -> bool:
        return self.state.status is MarketStatus.OPEN


def make_settings(**overrides):
    values = {
        "RESEARCH_PROVIDER_ORDER": ("openai",),
        "PERPLEXITY_API_KEY": "",
        "OPENAI_API_KEY": "fixture-key",
        "ANTHROPIC_API_KEY": "",
        "RESEARCH_PERPLEXITY_MODEL": "anthropic/claude-sonnet-5-5",
        "RESEARCH_OPENAI_MODEL": "gpt-6-luna",
        "RESEARCH_OPENAI_CONFIRM_MODEL": "gpt-5.6-luna",
        "RESEARCH_THESIS_MAX_AGE_H": 96,
        "RESEARCH_MAX_ADJUSTMENT": 1,
        "RESEARCH_WEEKLY_BUDGET_USD": 25,
        "RESEARCH_EXIT_RESERVE_PCT": 20,
        "RESEARCH_MAX_MODEL_EXITS_PER_SESSION": 4,
        "RESEARCH_SHARE_NOTES": False,
        "MIN_CONVICTION": 6,
    }
    return SimpleNamespace(**(values | overrides))


def make_story(story_id: str, symbol: str, now_utc: datetime, *, materiality: int = 8) -> NewsEvent:
    ev = Evidence(
        evidence_id=f"ev-{story_id}",
        title=f"{symbol} material filing {story_id}",
        url=f"https://www.sec.gov/archives/edgar/data/1000/{story_id}.htm",
        publisher="SEC",
        published_at=now_utc - timedelta(minutes=10),
        retrieved_at=now_utc,
        snippet=f"{symbol} material filing update {story_id}",
    )
    return NewsEvent(symbol, story_id, ev, materiality)


def make_security(symbol: str, now_utc: datetime, *, price: str = "100") -> SecurityInputs:
    return SecurityInputs(symbol, f"{symbol} Corp", "Technology", Decimal(price), now_utc, True)


def make_confirm_inputs(symbol: str, now_utc: datetime) -> dict:
    return {
        "symbol": symbol,
        "AS_OF": now_utc.isoformat(),
        "company_name": f"{symbol} Corp",
        "canonical_sector": "Technology",
        "reference_price": 100.0,
        "quote_at": now_utc.isoformat(),
        "metrics": {},
        "evidence": [],
        "trigger_evidence_ids": [],
        "entry_thesis": None,
        "current_thesis": None,
        "holding": {"held": True},
        "context": {},
    }


def make_book(now_utc: datetime, holdings=()) -> BookSnapshot:
    return BookSnapshot(
        now_utc,
        "run-1",
        Decimal("100000"),
        Decimal("100000"),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("100000"),
        Decimal("100000"),
        tuple(holdings),
        (),
        (),
        (),
    )


def make_ledger(state: StateStore, journal: Journal, clock: FakeLoopClock, holdings=()) -> Ledger:
    led = Ledger(state, journal, clock=clock.now_utc)
    led.snapshot = lambda: make_book(clock.now_utc(), holdings)
    return led


def openai_response_json(model: str, payload: dict, *, grounded_url: str | None = None) -> dict:
    tools = []
    if grounded_url:
        tools.append({
            "type": "web_search_call",
            "status": "completed",
            "action": {"sources": [{"url": grounded_url, "title": "Filing"}]},
        })
    return {
        "status": "completed",
        "model": model,
        "output": [
            *tools,
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(payload)}]},
        ],
    }


def draft_payload(
    symbol: str,
    evidence_id: str,
    *,
    direction: str = "BUY",
    conviction: int = 9,
    held: bool = False,
) -> dict:
    return {
        "symbol": symbol,
        "direction": direction,
        "conviction": conviction,
        "summary": f"{symbol} summary",
        "bull_case": "Upside",
        "bear_case": "Downside",
        "claims": [{"text": f"{symbol} reported filing update.", "evidence_ids": [evidence_id]}],
        "catalysts": [],
        "risks": [],
        "thesis_break": "Guidance withdrawn",
        "target_price": None,
        "thesis_change": "broken" if held and direction == "EXIT_PROPOSED" else ("unchanged" if held else "new"),
        "horizon_days": 15,
    }


def build_offline_scheduler(tmp_path: Path, monkeypatch, clock: FakeLoopClock, *, research):
    monkeypatch.setattr(Config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sched_mod, "_now_et", lambda: clock.now_et)
    monkeypatch.setattr(sched_mod, "_now_utc", clock.now_utc)
    calendar = OfflineCalendar(clock.now_et, open_market=True)
    alerts_log: list[tuple[str, str, str, str | None]] = []

    class DummyAlertService:
        def alert(self, severity, title, body, key=None, **kw):
            alerts_log.append((str(severity), title, body, key))
            return True

        def handle_health_transition(self, *a, **kw):
            return None

        def flush_blocked_buy_overflow(self, *a, **kw):
            return None

    async def noop_async(*a, **kw):
        return None

    broker = SimpleNamespace(
        close=noop_async,
        get_account=noop_async,
        get_positions=lambda: asyncio.sleep(0, result=[]),
        get_orders=lambda **kw: asyncio.sleep(0, result=[]),
    )
    options = SimpleNamespace(
        monitor=noop_async,
        scan=noop_async,
        handled_story_ids=lambda ids: set(),
        load_state=lambda: None,
        close=noop_async,
    )
    engine = SimpleNamespace(
        monitor_tick=noop_async,
        drain=lambda timeout: asyncio.sleep(0, result=True),
        resume_pending=noop_async,
        execute_due=lambda: asyncio.sleep(0, result=()),
        recheck_probe_stops=noop_async,
    )
    http = SimpleNamespace(close=noop_async)
    discord = SimpleNamespace(enabled=False, send_alert=noop_async, close=noop_async)
    telegram = SimpleNamespace(enabled=False, send_alert=noop_async, close=noop_async)
    heartbeat = SimpleNamespace(beat=noop_async, close=noop_async)
    macro = SimpleNamespace(check=noop_async)
    assets = SimpleNamespace(refresh=noop_async, get_asset_meta=lambda sym: None)
    prices = SimpleNamespace(get_quotes=lambda syms, **kw: asyncio.sleep(0, result={}))
    fundamentals = SimpleNamespace(
        fetch_company=lambda sym: asyncio.sleep(0, result=None),
        cached_company=lambda sym: None,
        fetch_releases=lambda syms, now: asyncio.sleep(0, result=()),
    )
    news_svc = SimpleNamespace(close=noop_async)
    tipranks = SimpleNamespace(poll=noop_async)
    runtime = SimpleNamespace(publish=lambda *a, **kw: None)

    sched = sched_mod.StockAgentScheduler(
        services=SimpleNamespace(
            broker=broker,
            calendar=calendar,
            pause_file=tmp_path / "pause-trading",
            runtime=runtime,
            engine=engine,
            options=options,
            http=http,
            discord=discord,
            telegram=telegram,
            alerts=DummyAlertService(),
            heartbeat=heartbeat,
            macro=macro,
            assets=assets,
            prices=prices,
            fundamentals=fundamentals,
            news=news_svc,
            tipranks=tipranks,
            research=research,
        ),
    )
    sched.store.open()
    sched.ledger.snapshot = lambda: make_book(clock.now_utc())
    sched.ledger.last_snapshot = lambda: make_book(clock.now_utc())
    sched._normalised = True
    sched._reconciled = True
    sched._engine_resumed = True
    sched._state_ready = True
    sched._last_reconcile_at = clock.now_utc()

    async def fake_reconcile(*_a, **_kw):
        sched._last_reconcile_at = clock.now_utc()
        sched._reconciled = True

    monkeypatch.setattr(sched, "_reconcile_scheduler", fake_reconcile)
    monkeypatch.setattr(sched, "_evaluate_margin_guard", noop_async)
    monkeypatch.setattr(sched, "_drive_order_lane", noop_async)
    monkeypatch.setattr(sched, "_drive_options_monitor", noop_async)
    monkeypatch.setattr(sched, "_alert_entry_locks", noop_async)
    for pred in (
        "_should_refresh_assets",
        "_should_run_macro_check",
        "_should_run_earnings_check",
        "_should_run_daily_prescan",
        "_should_send_morning_brief",
        "_should_send_daily_summary",
        "_summary_ready",
        "_should_run_shadow_close",
        "_should_run_research_shadow",
        "_should_run_weekly",
        "_should_run_midweek",
        "_should_run_options_scan",
    ):
        monkeypatch.setattr(sched, pred, lambda *_a, **_kw: False)
    return sched, calendar, alerts_log


@pytest.fixture(autouse=True)
def _forbid_network_in_new_tests(monkeypatch):
    """Scratch-level network guard: every new test in this module must make 0 socket calls."""
    attempts: list[tuple] = []

    def blocked_connect(self, address):
        attempts.append(("connect", address))
        raise AssertionError(f"Forbidden network connect attempt: {address!r}")

    def blocked_connect_ex(self, address):
        attempts.append(("connect_ex", address))
        raise AssertionError(f"Forbidden network connect_ex attempt: {address!r}")

    def blocked_getaddrinfo(*args, **kwargs):
        attempts.append(("getaddrinfo", args[:2]))
        raise AssertionError(f"Forbidden DNS getaddrinfo attempt: {args[:2]!r}")

    monkeypatch.setattr(socket.socket, "connect", blocked_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", blocked_getaddrinfo)
    yield attempts
    assert attempts == []


def test_no_getattr_fallback_on_analysis_busy(tmp_path, monkeypatch):
    """Lead Condition 1: StockAgentScheduler calls self.research.analysis_busy() directly."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 9, 30, tzinfo=ET))
        bad_stub = SimpleNamespace(
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            unqueued_proposals=lambda: ((), ()),
            run=lambda *a, **kw: asyncio.sleep(0, result=JobOutcome(JobStatus.DONE)),
        )
        sched, _, _ = build_offline_scheduler(tmp_path, monkeypatch, clock, research=bad_stub)
        monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
        monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)
        monkeypatch.setattr(sched, "_should_check_regime", lambda *_: False)
        try:
            with pytest.raises(AttributeError, match="analysis_busy"):
                await sched._tick(clock.now_et)
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_analysis_lock_jobs_derived_from_scheduler_and_source_scan():
    """L3, L4, SN-c: derive lock-taking jobs from scheduler AST and scan pipeline/llm/sources for threads/tasks."""
    sched_tree = ast.parse((REPO_ROOT / "stock_agent/scheduler.py").read_text())
    sched_class = next(
        node for node in sched_tree.body if isinstance(node, ast.ClassDef) and node.name == "StockAgentScheduler"
    )
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in sched_class.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    direct_lock_methods: set[str] = {"_run_research"}
    method_calls: dict[str, set[str]] = {name: set() for name in methods}

    def walk_sync_or_awaited_body(node: ast.AST, out_calls: set[str], out_direct: bool) -> bool:
        hit_direct = out_direct
        for child in ast.iter_child_nodes(node):
            # Do not cross into a deferred task spawn self._run_scheduled_job(..., lambda: ...)
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == "self"
                and child.func.attr in {"_schedule_job", "_run_scheduled_job"}
            ):
                continue
            if isinstance(child, ast.Attribute):
                if (
                    isinstance(child.value, ast.Attribute)
                    and isinstance(child.value.value, ast.Name)
                    and child.value.value.id == "self"
                    and child.value.attr == "research"
                    and child.attr in {"run", "run_entry_handoff"}
                ):
                    hit_direct = True
                elif isinstance(child.value, ast.Name) and child.value.id == "self" and child.attr in methods:
                    out_calls.add(child.attr)
            hit_direct = walk_sync_or_awaited_body(child, out_calls, hit_direct)
        return hit_direct

    for name, fn in methods.items():
        if walk_sync_or_awaited_body(fn, method_calls[name], False):
            direct_lock_methods.add(name)

    lock_methods = set(direct_lock_methods)
    changed = True
    while changed:
        changed = False
        for name, callees in method_calls.items():
            if name not in lock_methods and (callees & lock_methods):
                lock_methods.add(name)
                changed = True

    def resolve_str(expr: ast.AST, local_consts: dict[str, str]) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name):
            return local_consts.get(expr.id)
        return None

    def callback_uses_lock(cb_node: ast.AST) -> bool:
        for node in ast.walk(cb_node):
            if isinstance(node, ast.Attribute):
                if isinstance(node.value, ast.Name) and node.value.id == "self" and node.attr in lock_methods:
                    return True
                if (
                    isinstance(node.value, ast.Attribute)
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == "self"
                    and node.value.attr == "research"
                    and node.attr in {"run", "run_entry_handoff"}
                ):
                    return True
        return False

    derived_jobs: set[str] = set()
    for fn in methods.values():
        local_consts: dict[str, str] = {}
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Tuple):
                if isinstance(sub.value, ast.Tuple):
                    for tgt, val in zip(sub.targets[0].elts, sub.value.elts):
                        if isinstance(tgt, ast.Name) and isinstance(val, ast.Constant) and isinstance(val.value, str):
                            local_consts[tgt.id] = val.value
        for sub in ast.walk(fn):
            # self._schedule_job(name, ..., cb, ...) or self._run_scheduled_job(name, ..., cb, ...)
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "self"
                and sub.func.attr in {"_schedule_job", "_run_scheduled_job"}
                and len(sub.args) >= 3
            ):
                jname = resolve_str(sub.args[0], local_consts)
                if jname and callback_uses_lock(sub.args[2]):
                    derived_jobs.add(jname)
            # Tuple table in _tick: ("prescan", self._should_..., self._run_..., timeout)
            if (
                isinstance(sub, ast.Tuple)
                and len(sub.elts) == 4
                and isinstance(sub.elts[0], ast.Constant)
                and isinstance(sub.elts[0].value, str)
                and callback_uses_lock(sub.elts[2])
            ):
                derived_jobs.add(sub.elts[0].value)

    assert derived_jobs == {
        "live_news",
        "entry_handoff",
        "catchup",
        "market_move_rescan",
        "earnings",
        "prescan",
        "weekly",
        "midweek",
    }
    assert frozenset(derived_jobs) == sched_mod.ANALYSIS_LOCK_JOBS
    assert sched_mod.NEWS_JOB_TIMEOUT_SECONDS == 305

    # L3 + SN-c source scan over research_pipeline.py, llm_client.py, research_sources.py
    forbidden_calls = {"to_thread", "run_in_executor", "create_task"}
    scanned_files = (
        "stock_agent/research_pipeline.py",
        "stock_agent/llm_client.py",
        "stock_agent/research_sources.py",
    )
    for rel in scanned_files:
        tree = ast.parse((REPO_ROOT / rel).read_text())
        hits = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_calls:
                    hits.append((rel, node.lineno, node.func.attr))
                elif isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                    hits.append((rel, node.lineno, node.func.id))
        assert not hits, f"Forbidden background concurrency primitive found: {hits}"


def test_prescan_contention_defers_live_news_then_grants_full_150s_work_budget(tmp_path, monkeypatch):
    """R1, R2, R3, R6(a), RN1, RN2, RN5a, K-b: real prescan lock contention >130s + 80s own work succeeds."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 9, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state_pipe.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=False)

        prescan_entered = asyncio.Event()
        release_prescan = asyncio.Event()
        news_eval_started = asyncio.Event()
        release_news_eval = asyncio.Event()
        regime_calls: list[datetime] = []

        story = make_story("nvda-1", "NVDA", clock.now_utc() + timedelta(minutes=30))

        class Sources:
            async def universe(self, now):
                return ("NVDA",)

            async def securities(self, symbols, now, **kw):
                if kw.get("prescan"):
                    prescan_entered.set()
                    await release_prescan.wait()
                    return {}
                await clock.advance(60)
                return {sym: make_security(sym, now) for sym in symbols}

            async def news(self, symbols, now):
                return (story,)

        async def endpoint(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            news_eval_started.set()
            await release_news_eval.wait()
            payload = draft_payload("NVDA", story.evidence.evidence_id, direction="BUY", conviction=9)
            return httpx.Response(
                200,
                json=openai_response_json(body["model"], payload, grounded_url=story.evidence.url),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, Sources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            sched, sched_cal, _ = build_offline_scheduler(tmp_path, monkeypatch, clock, research=pipe)
            monkeypatch.setattr(
                sched, "_check_for_market_event",
                lambda: asyncio.sleep(0, result=regime_calls.append(clock.now_et) or JobOutcome(JobStatus.DONE)),
            )
            monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
            monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)

            try:
                # Start real prescan holding pipe._analysis_lock at 09:00 ET
                prescan_task = asyncio.create_task(pipe.run("prescan"))
                await prescan_entered.wait()

                # Cross into regular open at 09:30 ET while prescan still holds _analysis_lock
                await clock.advance(1800)  # 09:30:00 ET
                cal.state = MarketState(MarketStatus.OPEN, MarketSource.LIVE, cal.session)
                sched_cal.state = MarketState(MarketStatus.OPEN, MarketSource.LIVE, sched_cal.session)

                # Tick at 09:30:00, 09:31:00, 09:32:10 (130s of open contention while prescan holds lock)
                await sched._tick(clock.now_et)
                assert "live_news" not in sched._job_tasks
                assert pipe.analysis_busy() is True
                assert sched._last_news_at is None
                if "market_regime" in sched._job_tasks:
                    await sched._job_tasks["market_regime"]
                    await sched._collect_finished_jobs()
                assert len(regime_calls) == 1

                await clock.advance(60)   # 09:31:00 ET
                await sched._tick(clock.now_et)
                assert "live_news" not in sched._job_tasks
                assert sched._last_news_at is None
                assert len(regime_calls) == 1  # <180s so market_regime does NOT replay early

                await clock.advance(70)   # 09:32:10 ET (130s deferred)
                await sched._tick(clock.now_et)
                assert "live_news" not in sched._job_tasks
                assert sched._last_news_at is None
                # Zero live_news job_runs rows written while deferred
                with sched.store.transaction() as conn:
                    rows = conn.execute("SELECT * FROM job_runs WHERE job='live_news'").fetchall()
                assert rows == []

                # Release prescan at 09:32:10 ET
                release_prescan.set()
                await prescan_task
                assert pipe.analysis_busy() is False

                # Next regular tick at 09:32:40 ET: live_news launches immediately on first eligible tick!
                await clock.advance(30)   # 09:32:40 ET
                await sched._tick(clock.now_et)
                assert "live_news" in sched._job_tasks
                assert sched._last_news_at == clock.now_et

                await news_eval_started.wait()
                # Spend 20s in LLM (+60s in securities = 80s own work; 130s contention + 80s own = 210s > 150s!)
                await clock.advance(20)
                release_news_eval.set()
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

                with sched.store.transaction() as conn:
                    news_rows = conn.execute("SELECT status, detail_json FROM job_runs WHERE job='live_news'").fetchall()
                assert len(news_rows) == 1
                assert news_rows[0]["status"] == JobStatus.DONE.value
                work_row = rstore.work_state(pipe._story_key(story))
                assert work_row is not None and work_row["status"] != "started"
            finally:
                release_prescan.set()
                release_news_eval.set()
                await asyncio.gather(prescan_task, return_exceptions=True)
                await sched._cleanup()
                state.close()

    asyncio.run(check())


def test_fifo_waiter_counter_balance_and_entry_handoff(tmp_path):
    """RN2, SN-a: asyncio.Lock preserves FIFO, counter covers run() and run_entry_handoff() and balances on cancel/timeout."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 9, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=True)

        order: list[str] = []
        hold_first = asyncio.Event()
        first_in = asyncio.Event()
        hold_second = asyncio.Event()
        second_in = asyncio.Event()

        class Sources:
            async def universe(self, now):
                return ("AAPL",)

            async def releases(self, symbols, now):
                order.append("earnings")
                second_in.set()
                await hold_second.wait()
                return ()

            async def news(self, symbols, now):
                order.append("news")
                return ()

            async def securities(self, symbols, now, **kw):
                if kw.get("prescan"):
                    order.append("prescan")
                    first_in.set()
                    await hold_first.wait()
                return {}

        pipe = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(), rstore, Sources(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
        )
        try:
            assert pipe.analysis_busy() is False
            t1 = asyncio.create_task(pipe.run("prescan"))
            await first_in.wait()
            assert pipe.analysis_busy() is True
            assert pipe._analysis_waiters_or_holders == 1

            # Queue earnings waiter behind prescan, then news waiter behind earnings
            t2 = asyncio.create_task(pipe.run("earnings"))
            await asyncio.sleep(0)
            t3 = asyncio.create_task(pipe.run("news"))
            await asyncio.sleep(0)
            assert pipe._analysis_waiters_or_holders == 3

            # Same-tick entry_handoff sees lock held and skips cleanly without corrupting counter
            ho_while_locked = await pipe.run_entry_handoff()
            assert ho_while_locked.status is JobStatus.DONE
            assert pipe._analysis_waiters_or_holders == 3

            # Release prescan: before t2 even finishes, analysis_busy() stays True (no race gap) and FIFO holds!
            hold_first.set()
            await t1
            assert pipe.analysis_busy() is True
            await second_in.wait()
            assert order == ["prescan", "earnings"]

            # Advance 151s while earnings still holds lock -> t3 (news) hits 150s lock-acquisition timeout!
            await clock.advance(NEWS_LOCK_WAIT_TIMEOUT_SECONDS + 1)
            news_out = await t3
            assert news_out.status is JobStatus.FAILED
            assert news_out.detail == {"reason": "analysis_lock_timeout", "requeued": 0}
            assert pipe._analysis_waiters_or_holders == 1

            # Cancel earnings while holding lock -> counter decrements cleanly to 0
            t2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t2
            assert pipe._analysis_waiters_or_holders == 0
            assert pipe.analysis_busy() is False

            # Now test run_entry_handoff() counter wrapping when lock is free (normal + cancelled)
            handoff_entered = asyncio.Event()
            release_handoff = asyncio.Event()

            async def slow_sweep(funnel, outcomes):
                assert pipe.analysis_busy() is True
                assert pipe._analysis_waiters_or_holders == 1
                handoff_entered.set()
                await release_handoff.wait()

            pipe._sweep_handoffs = slow_sweep
            ho_task = asyncio.create_task(pipe.run_entry_handoff())
            await handoff_entered.wait()
            assert pipe.analysis_busy() is True
            ho_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ho_task
            assert pipe._analysis_waiters_or_holders == 0
            assert pipe.analysis_busy() is False
        finally:
            hold_first.set()
            hold_second.set()
            state.close()

    asyncio.run(check())


def test_story_own_work_expiry_requeues_active_story_recovers_earlier_proposal_and_caps_at_3(tmp_path):
    """R4, R5, R6(c)(d)(f), RN3, RN5c, S-N1, S-N3, S-N4, SN-b, K-c: story CAS + recovery + 3-attempt cap + historical rows."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=True)

        # Seed the two exact historical 'started' AMD rows from server facts (R4, R6(d))
        hist_rows = (
            ("news:dd225e0000000000000000000000000000000000000000000000000000000001", "AMD", "2026-11-30T14:30:01+00:00"),
            ("news:48f9a10000000000000000000000000000000000000000000000000000000002", "AMD", "2026-12-03T14:30:02+00:00"),
        )
        with state.transaction() as conn:
            for wkey, sym, c_at in hist_rows:
                conn.execute(
                    "INSERT INTO research_work(work_key, symbol, claimed_at, status, attempts) VALUES(?, ?, ?, 'started', 1)",
                    (wkey, sym, c_at),
                )
        before_hist = [dict(rstore.work_state(wkey)) for wkey, _, _ in hist_rows]

        # SN-b: check truthiness compatibility with research_shadow.py
        shadow_claim = rstore.claim_work("shadow:compat", "MSFT", clock.now_utc())
        assert bool(shadow_claim) is True
        assert rstore.claim_work("shadow:compat", "MSFT", clock.now_utc()) is None

        story_fast = make_story("fast-1", "AAPL", clock.now_utc(), materiality=9)
        story_slow = make_story("slow-1", "AMD", clock.now_utc(), materiality=8)
        feed_stories: list[NewsEvent] = [story_fast, story_slow]
        slow_should_hang = True
        slow_started = asyncio.Event()

        class Sources:
            async def universe(self, now):
                return ("AAPL", "AMD")

            async def news(self, symbols, now):
                if slow_should_hang:
                    await clock.advance(130)
                return tuple(feed_stories)

            async def securities(self, symbols, now, **kw):
                return {sym: make_security(sym, now) for sym in symbols}

        async def endpoint(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            prompt_text = json.dumps(body["input"])
            if "AAPL" in prompt_text:
                payload = draft_payload("AAPL", story_fast.evidence.evidence_id, direction="BUY", conviction=9)
                return httpx.Response(
                    200,
                    json=openai_response_json(body["model"], payload, grounded_url=story_fast.evidence.url),
                )
            if slow_should_hang:
                slow_started.set()
                await asyncio.Event().wait()
            payload = draft_payload("AMD", story_slow.evidence.evidence_id, direction="BUY", conviction=9)
            return httpx.Response(
                200,
                json=openai_response_json(body["model"], payload, grounded_url=story_slow.evidence.url),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, Sources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )

            # Attempt 1: story_fast completes a BUY proposal; story_slow hangs past 150s timer_b (130s + 21s > 150s)!
            run1 = asyncio.create_task(pipe.run("news"))
            await slow_started.wait()
            # LLM spend reservation was created before POST; verify it stays charged after cancel (S-N4)
            await clock.advance(20)
            out1 = await await_done(run1)
            assert isinstance(shadow_claim, WorkClaim)
            assert out1.status is JobStatus.FAILED
            assert out1.detail["reason"] == "work_time_budget_requeued"
            assert out1.detail["requeued"] == 1
            # Story 1's completed proposal WAS recovered!
            assert len(out1.intents) == 1 and out1.intents[0].symbol == "AAPL"
            ledger.enqueue_intents(out1.intents)
            if out1.option_candidates:
                pipe.acknowledge_options(tuple(c.story_id for c in out1.option_candidates))

            slow_key = pipe._story_key(story_slow)
            st1 = rstore.work_state(slow_key)
            assert st1["status"] == "retry"
            assert st1["attempts"] == 1
            assert st1["retry_after_s"] == int((clock.now_utc() + timedelta(minutes=2)).timestamp())
            assert json.loads(st1["details_json"])["story"]["story_id"] == "slow-1"

            # Conservative LLM spend stays charged (settled_microusd IS NULL, reserved_microusd > 0)
            with state.transaction() as conn:
                unsettled = conn.execute(
                    "SELECT COUNT(*) AS n FROM research_usage WHERE settled_microusd IS NULL AND reserved_microusd > 0",
                ).fetchone()["n"]
            assert unsettled >= 1

            # Next slot (+125s): feed no longer returns story_slow, so ONLY retry_story_payloads redraws it!
            feed_stories = []
            slow_started.clear()
            await clock.advance(125)
            run2 = asyncio.create_task(pipe.run("news"))
            await slow_started.wait()
            assert rstore.work_state(slow_key)["attempts"] == 2
            await clock.advance(20)
            out2 = await run2
            assert out2.detail["reason"] == "work_time_budget_requeued"
            assert out2.detail["requeued"] == 1
            assert rstore.work_state(slow_key)["status"] == "retry"

            # Attempt 3 (+125s): hits attempt cap -> 'unavailable', retry_after_s NULL, no story payload!
            slow_started.clear()
            await clock.advance(125)
            run3 = asyncio.create_task(pipe.run("news"))
            await slow_started.wait()
            assert rstore.work_state(slow_key)["attempts"] == 3
            await clock.advance(20)
            out3 = await run3
            assert out3.status is JobStatus.FAILED
            assert out3.detail["reason"] == "work_time_budget_exhausted"
            assert out3.detail["requeued"] == 0
            st3 = rstore.work_state(slow_key)
            assert st3["status"] == "unavailable"
            assert st3["retry_after_s"] is None
            assert "story" not in json.loads(st3["details_json"])

            # Subsequent slot (+180s): capped story is never redrawn
            slow_should_hang = False
            await clock.advance(180)
            out4 = await pipe.run("news")
            assert out4.status is JobStatus.DONE
            assert rstore.work_state(slow_key)["status"] == "unavailable"

            # Historical 'started' AMD rows remain byte-for-byte identical (R4, R6(d))
            after_hist = [dict(rstore.work_state(wkey)) for wkey, _, _ in hist_rows]
            assert after_hist == before_hist
        state.close()

    asyncio.run(check())


def test_story_requeued_on_attempt_1_succeeds_on_attempt_2(tmp_path):
    """R6(c): timed-out story transitions 'started' -> 'retry' (+2m) and completes cleanly on next slot."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 30, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=True)

        story = make_story("msft-win", "MSFT", clock.now_utc(), materiality=9)
        hang = True
        entered = asyncio.Event()
        feed = [story]

        class Sources:
            async def universe(self, now):
                return ("MSFT",)

            async def news(self, symbols, now):
                if hang:
                    await clock.advance(130)
                return tuple(feed)

            async def securities(self, symbols, now, **kw):
                return {sym: make_security(sym, now) for sym in symbols}

        async def endpoint(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if hang:
                entered.set()
                await asyncio.Event().wait()
            payload = draft_payload("MSFT", story.evidence.evidence_id, direction="BUY", conviction=9)
            return httpx.Response(
                200,
                json=openai_response_json(body["model"], payload, grounded_url=story.evidence.url),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, Sources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            t1 = asyncio.create_task(pipe.run("news"))
            await entered.wait()
            await clock.advance(20)
            res1 = await await_done(t1)
            assert res1.detail["reason"] == "work_time_budget_requeued"

            feed = []
            hang = False
            await clock.advance(125)
            res2 = await pipe.run("news")
            assert res2.status is JobStatus.DONE
            assert len(res2.intents) == 1 and res2.intents[0].symbol == "MSFT"
            row = rstore.work_state(pipe._story_key(story))
            assert row["attempts"] == 2 and row["thesis_id"] is not None
        state.close()

    asyncio.run(check())


def test_story_cas_all_negative_guards_and_error_codes(tmp_path):
    """RN5c, SN-d, SN-e, SN-f, K-a, K-c: every negative story CAS guard, post-commit scope, cancel/shutdown/DB error."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 11, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=True)
        now = clock.now_utc()

        # 1. Direct SQLite negative predicates on requeue_expired_work:
        def fresh_claim(tag: str) -> tuple[WorkClaim, NewsEvent]:
            st = make_story(f"raw-story-{tag}", "AAPL", now)
            key = ResearchPipeline._story_key(st)
            claim = rstore.claim_work(key, "AAPL", now)
            assert claim is not None
            return claim, st

        # (a) Mismatched claimed_at or attempts -> unresolved, untouched
        c_mis, st_mis = fresh_claim("mismatch")
        assert rstore.requeue_expired_work(
            WorkClaim(c_mis.work_key, "AAPL", "1999-01-01T00:00:00+00:00", 1),
            now=now, story_payload=st_mis.payload(), option_idea_id=st_mis.story_id,
        ) == "unresolved"
        assert rstore.requeue_expired_work(
            WorkClaim(c_mis.work_key, "AAPL", c_mis.claimed_at, 2),
            now=now, story_payload=st_mis.payload(), option_idea_id=st_mis.story_id,
        ) == "unresolved"
        assert rstore.work_state(c_mis.work_key)["status"] == "started"

        # (b) Downstream thesis exists -> unresolved, untouched
        c_th, st_th = fresh_claim("thesis")
        ledger.record_thesis("AAPL", {"x": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=c_th.work_key)
        assert rstore.requeue_expired_work(
            c_th, now=now, story_payload=st_th.payload(), option_idea_id=st_th.story_id,
        ) == "unresolved"
        assert rstore.work_state(c_th.work_key)["status"] == "started"

        # (c) Downstream order_intents by raw dedupe_key, 'handoff:' dedupe_key, AND decision_id (K-c)
        for mode in ("raw_dedupe", "handoff_dedupe", "decision_id"):
            c_int, st_int = fresh_claim(f"intent-{mode}")
            dkey = (
                c_int.work_key if mode == "raw_dedupe"
                else f"handoff:{c_int.work_key}" if mode == "handoff_dedupe"
                else f"other:{mode}"
            )
            dec_id = c_int.work_key if mode == "decision_id" else "other-decision"
            with state.transaction() as conn:
                conn.execute(
                    """INSERT INTO order_intents(
                        intent_id, client_order_id, dedupe_key, symbol, side, status, created_at, updated_at, decision_id
                    ) VALUES(?, ?, ?, 'AAPL', 'buy', 'queued', ?, ?, ?)""",
                    (f"id-{mode}", f"cid-{mode}", dkey, now.isoformat(), now.isoformat(), dec_id),
                )
            assert rstore.requeue_expired_work(
                c_int, now=now, story_payload=st_int.payload(), option_idea_id=st_int.story_id,
            ) == "unresolved"
            assert rstore.work_state(c_int.work_key)["status"] == "started"

        # (d) Downstream research_pending_buys -> unresolved
        c_pb, st_pb = fresh_claim("pending-buy")
        with state.transaction() as conn:
            conn.execute(
                """INSERT INTO research_pending_buys(
                    work_key, symbol, session_date, thesis_id, due_at_s, expires_at_s, status, details_json
                ) VALUES(?, 'AAPL', '2026-11-27', 'th-1', 1, 2, 'waiting', '{}')""",
                (c_pb.work_key,),
            )
        assert rstore.requeue_expired_work(
            c_pb, now=now, story_payload=st_pb.payload(), option_idea_id=st_pb.story_id,
        ) == "unresolved"

        # (e) Downstream research_confirmations -> unresolved
        c_cf, st_cf = fresh_claim("conf")
        with state.transaction() as conn:
            conn.execute(
                """INSERT INTO research_confirmations(
                    work_key, symbol, position_id, due_at_s, expires_at_s, status, payload_json
                ) VALUES(?, 'AAPL', 'p-1', 1, 2, 'waiting', '{}')""",
                (c_cf.work_key,),
            )
        assert rstore.requeue_expired_work(
            c_cf, now=now, story_payload=st_cf.payload(), option_idea_id=st_cf.story_id,
        ) == "unresolved"

        # (f) SN-d: UNHASHED story.story_id in research_option_ideas blocks requeue!
        c_opt, st_opt = fresh_claim("option-unhashed")
        idea = OptionIdea("AAPL", Direction.BUY, st_opt.story_id, "th-opt", 8, 9, now, ("ev",))
        rstore.record_option_idea(st_opt.story_id, idea, now + timedelta(minutes=30))
        assert rstore.requeue_expired_work(
            c_opt, now=now, story_payload=st_opt.payload(), option_idea_id=st_opt.story_id,
        ) == "unresolved"
        assert rstore.work_state(c_opt.work_key)["status"] == "started"

        # 2. Pipeline runtime checks:
        alerts_seen: list[tuple] = []
        alert_sink = SimpleNamespace(alert=lambda sev, title, body, key=None: alerts_seen.append((sev, title, body, key)))

        # (g) Zero-claim work timeout (expires in sources.news before any claim_work) -> 'work_time_budget', requeued=0
        news_in = asyncio.Event()

        class SlowNewsSources:
            async def universe(self, now):
                return ("AAPL",)

            async def news(self, symbols, now):
                news_in.set()
                await asyncio.Event().wait()

            async def securities(self, symbols, now, **kw):
                return {}

        pipe_zero = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(), rstore, SlowNewsSources(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {}, alerts=alert_sink,
        )
        tz = asyncio.create_task(pipe_zero.run("news"))
        await news_in.wait()
        await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
        out_zero = await tz
        assert out_zero.status is JobStatus.FAILED
        assert out_zero.detail["reason"] == "work_time_budget"
        assert out_zero.detail["requeued"] == 0
        assert alerts_seen == []

        # (h) SN-e: Timer B expires during post-commit alert (:1105-1110) AFTER synchronous commit (:1089)
        post_commit_story = make_story("post-commit-1", "NVDA", clock.now_utc())
        alert_hang = asyncio.Event()
        blocker_gate = ResearchGate(
            ledger, SimpleNamespace(research_entry_blockers=lambda *_: ("quote_stale_or_unavailable",)), cfg,
        )

        async def slow_alert(sev, title, body, key=None):
            alert_hang.set()
            await asyncio.Event().wait()

        class OneStorySources:
            def __init__(self, st):
                self.st = st

            async def universe(self, now):
                return (self.st.symbol,)

            async def news(self, symbols, now):
                return (self.st,)

            async def securities(self, symbols, now, **kw):
                return {self.st.symbol: make_security(self.st.symbol, now)}

        async def fast_endpoint(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            payload = draft_payload("NVDA", post_commit_story.evidence.evidence_id, direction="BUY", conviction=9)
            return httpx.Response(
                200, json=openai_response_json(body["model"], payload, grounded_url=post_commit_story.evidence.url),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(fast_endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe_post = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, OneStorySources(post_commit_story), blocker_gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
                alerts=SimpleNamespace(alert=slow_alert),
            )
            tp = asyncio.create_task(pipe_post.run("news"))
            await alert_hang.wait()
            # At this point synchronous commit finished and active_work was cleared!
            await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
            out_post = await tp
            assert out_post.detail["reason"] == "work_time_budget"
            assert out_post.detail["requeued"] == 0
            pc_row = rstore.work_state(pipe_post._story_key(post_commit_story))
            assert pc_row["status"] == "no_action" and pc_row["thesis_id"] is not None

        # (i) K-a: Downstream plain TimeoutError when timer_b did NOT expire -> propagates, no CAS!
        plain_to_story = make_story("plain-timeout", "GOOG", clock.now_utc())
        bad_analyst = SimpleNamespace(evaluate=lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("provider_bug")))
        pipe_plain = ResearchPipeline(
            cfg, ledger, cal, bad_analyst, rstore, OneStorySources(plain_to_story), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
        )
        with pytest.raises(TimeoutError, match="provider_bug"):
            await pipe_plain.run("news")
        assert rstore.work_state(pipe_plain._story_key(plain_to_story))["status"] == "started"

        # (j) K-a: Child catches CancelledError and raises replacement TimeoutError as timer_b expires -> unresolved, DB untouched!
        rep_story = make_story("replaced-cancel", "META", clock.now_utc())
        rep_in = asyncio.Event()

        async def replace_cancel_eval(*a, **kw):
            rep_in.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise TimeoutError("replaced_without_cause") from None

        pipe_rep = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(evaluate=replace_cancel_eval), rstore,
            OneStorySources(rep_story), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {}, alerts=alert_sink,
        )
        alerts_seen.clear()
        tr = asyncio.create_task(pipe_rep.run("news"))
        await rep_in.wait()
        await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
        out_rep = await tr
        assert out_rep.detail["reason"] == "work_time_budget_unresolved"
        assert out_rep.detail["requeued"] == 0
        assert rstore.work_state(pipe_rep._story_key(rep_story))["status"] == "started"
        assert len(alerts_seen) == 1

        # (k) Item 3 + Item 4: shutting_down() flips True mid-run before timer_b expires -> CancelledError, DB untouched!
        sd_story = make_story("shutting-down", "AMZN", clock.now_utc())
        sd_in = asyncio.Event()
        sd_flag = False

        async def hang_eval(*a, **kw):
            sd_in.set()
            await asyncio.Event().wait()

        pipe_sd = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(evaluate=hang_eval), rstore,
            OneStorySources(sd_story), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            alerts=alert_sink, shutting_down=lambda: sd_flag,
        )
        alerts_seen.clear()
        tsd = asyncio.create_task(pipe_sd.run("news"))
        await sd_in.wait()
        sd_flag = True
        await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
        with pytest.raises(asyncio.CancelledError):
            await tsd
        assert rstore.work_state(pipe_sd._story_key(sd_story))["status"] == "started"
        assert alerts_seen == []

        # (l) RN1 + K-a: External/outer cancel colliding at exact tick timer_b expires -> CancelledError, DB untouched!
        col_story = make_story("collide-cancel", "TSLA", clock.now_utc())
        sd_in.clear()
        pipe_col = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(evaluate=hang_eval), rstore,
            OneStorySources(col_story), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {}, alerts=alert_sink,
        )
        tcol = asyncio.create_task(pipe_col.run("news"))
        await sd_in.wait()
        # Advance past 150s AND issue external task.cancel() on the same turn so both cancels collide!
        clock.mono_offset += NEWS_WORK_TIMEOUT_SECONDS + 1
        tcol.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tcol
        assert rstore.work_state(pipe_col._story_key(col_story))["status"] == "started"

        # (m) RN5c: CAS database error -> 'work_time_budget_cas_error' + warning alert!
        err_story = make_story("cas-db-err", "NFLX", clock.now_utc())
        sd_in.clear()
        pipe_err = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(evaluate=hang_eval), rstore,
            OneStorySources(err_story), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {}, alerts=alert_sink,
        )
        orig_requeue = rstore.requeue_expired_work
        rstore.requeue_expired_work = lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O"))
        alerts_seen.clear()
        try:
            terr = asyncio.create_task(pipe_err.run("news"))
            await sd_in.wait()
            await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
            out_err = await terr
            assert out_err.detail["reason"] == "work_time_budget_cas_error"
            assert out_err.detail["requeued"] == 0
            assert len(alerts_seen) == 1
            # Fixed reason codes only — raw exception text "disk I/O" must NOT leak into alert body (S-N5)
            assert "disk I/O" not in alerts_seen[0][2]
        finally:
            rstore.requeue_expired_work = orig_requeue

        state.close()

    asyncio.run(check())


def test_confirmations_floor_multi_due_same_slot_cap_expiry_and_races(tmp_path):
    """C1-C6, SC1-SC4: >35s floor (due & same-slot), multi-due requeue, attempt 3, expiry race, atomic rollback, cancel races."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        cfg = make_settings(
            RESEARCH_PROVIDER_ORDER=("openai", "perplexity"),
            PERPLEXITY_API_KEY="fixture-pplx",
            RESEARCH_PERPLEXITY_CONFIRM_MODEL="",
        )
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=True)

        holding_a = Holding(
            "AAA", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-a", "AAA", opened_at=clock.now_utc()),
        )
        holding_b = Holding(
            "BBB", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-b", "BBB", opened_at=clock.now_utc()),
        )
        holding_c = Holding(
            "CCC", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-c", "CCC", opened_at=clock.now_utc()),
        )
        snapshot = SimpleNamespace(holdings=(holding_a, holding_b, holding_c))

        # Step 1 (C1 + C6 same-slot post-story confirmation):
        # Held story on AAA takes 120s in evaluate() -> only 30s (<=35s floor) left when _confirm(:1113) is reached!
        story_a = make_story("aaa-exit-1", "AAA", clock.now_utc())
        story_b = make_story("bbb-exit-1", "BBB", clock.now_utc())
        feed_stories = [story_a]
        confirm_calls: list[str] = []

        class Sources:
            async def universe(self, now):
                return ("AAA", "BBB", "CCC")

            async def news(self, symbols, now):
                if mode.get("news_delay"):
                    await clock.advance(mode["news_delay"])
                return tuple(feed_stories)

            async def securities(self, symbols, now, **kw):
                return {sym: make_security(sym, now) for sym in symbols}

        mode = {"news_delay": 100.0, "eval_delay": 20.0, "hang_confirm_sym": None}
        confirm_hang_entered = asyncio.Event()

        async def on_route_fail(_err) -> None:
            if mode["hang_confirm_sym"] is not None:
                await clock.advance(130)

        async def endpoint(request: httpx.Request) -> httpx.Response:
            if "perplexity" in str(request.url):
                return httpx.Response(503)
            body = json.loads(request.content)
            prompt_text = json.dumps(body["input"])
            if body["model"] == "gpt-5.6-luna":
                sym = "AAA" if "AAA Corp" in prompt_text else "BBB" if "BBB Corp" in prompt_text else "CCC"
                confirm_calls.append(sym)
                if mode["hang_confirm_sym"] == sym:
                    confirm_hang_entered.set()
                    await asyncio.Event().wait()
                if mode.get("confirm_delay_a") and sym == "AAA":
                    await clock.advance(mode["confirm_delay_a"])
                val = {
                    "symbol": sym,
                    "verdict": "CONFIRM_BREAK",
                    "conviction": 8,
                    "reason": "Confirmed break",
                    "evidence_ids": [f"ev-{sym.lower()}-exit-1"],
                }
                return httpx.Response(
                    200,
                    json=openai_response_json(
                        body["model"], val, grounded_url=f"https://example.com/{sym.lower()}-exit-1",
                    ),
                )

            # Story evaluation
            sym = "AAA" if "AAA" in prompt_text else "BBB"
            ev_id = story_a.evidence.evidence_id if sym == "AAA" else story_b.evidence.evidence_id
            url = story_a.evidence.url if sym == "AAA" else story_b.evidence.url
            if mode["eval_delay"]:
                await clock.advance(mode["eval_delay"])
            payload = draft_payload(sym, ev_id, direction="EXIT_PROPOSED", conviction=9, held=True)
            return httpx.Response(200, json=openai_response_json(body["model"], payload, grounded_url=url))

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            analyst = Analyst(
                LLMClient(cfg, client=http, spend=rstore, on_failure=on_route_fail, now=clock.now_utc),
            )
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, Sources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )

            # Slot 1: AAA evaluate uses 120s -> 30s left (<=35s), so same-slot _confirm(:1113) does NOT claim AAA!
            out_slot1 = await pipe.run("news", snapshot)
            assert out_slot1.status is JobStatus.DONE
            assert confirm_calls == []
            key_a = pipe._story_key(story_a)
            with state.transaction() as conn:
                conf_a = conn.execute("SELECT * FROM research_confirmations WHERE work_key=?", (key_a,)).fetchone()
            assert conf_a["status"] == "waiting" and conf_a["attempts"] == 0
            assert rstore.work_state(key_a)["status"] == "confirmation_pending"

            # Slot 2: schedule BBB confirmation too so TWO confirmations (AAA and BBB) are due at once (C6)!
            feed_stories = [story_b]
            mode["news_delay"] = 100.0
            mode["eval_delay"] = 0.0
            mode["confirm_delay_a"] = 20.0  # 100s news + 20s AAA confirm = 120s -> leaves 30s (<=35s), so BBB due confirm is deferred by C1 floor!
            await clock.advance(10)
            out_slot2 = await pipe.run("news", snapshot)
            assert out_slot2.status is JobStatus.DONE
            assert confirm_calls == ["AAA"]  # AAA confirmed; BBB same-slot confirm skipped because <=35s remained!
            assert len(out_slot2.intents) == 1 and out_slot2.intents[0].symbol == "AAA" and out_slot2.intents[0].side == "sell"
            ledger.enqueue_intents(out_slot2.intents)
            key_b = pipe._story_key(story_b)
            with state.transaction() as conn:
                conf_b = conn.execute("SELECT * FROM research_confirmations WHERE work_key=?", (key_b,)).fetchone()
            assert conf_b["status"] == "waiting" and conf_b["attempts"] == 0

            # Slot 3 (C2 + C5 + SC1-SC3): BBB due confirmation claimed (>35s left), hangs past 150s timer_b!
            # Note SC2: BBB ALREADY has a 'held_review' thesis with decision_id = key_b in theses!
            with state.transaction() as conn:
                held_th = conn.execute(
                    "SELECT role FROM theses WHERE decision_id=?", (key_b,),
                ).fetchall()
            assert [r["role"] for r in held_th] == [ThesisRole.HELD_REVIEW.value]

            feed_stories = []
            mode["news_delay"] = 0.0
            mode["confirm_delay_a"] = 0.0
            mode["hang_confirm_sym"] = "BBB"
            confirm_calls.clear()
            confirm_hang_entered.clear()
            await clock.advance(70)
            t_conf1 = asyncio.create_task(pipe.run("news", snapshot))
            await confirm_hang_entered.wait()
            # Advance past 150s timer_b (130s + 21s > 150s) -> 'checking' -> 'waiting', due_at = now + 120s!
            await clock.advance(20)
            out_conf1 = await await_done(t_conf1)
            assert out_conf1.status is JobStatus.FAILED
            assert out_conf1.detail["reason"] == "work_time_budget_requeued"
            assert out_conf1.detail["requeued"] == 1
            with state.transaction() as conn:
                conf_b1 = conn.execute("SELECT * FROM research_confirmations WHERE work_key=?", (key_b,)).fetchone()
            assert conf_b1["status"] == "waiting"
            assert conf_b1["attempts"] == 1
            assert conf_b1["due_at_s"] == int((clock.now_utc() + timedelta(minutes=2)).timestamp())
            assert rstore.work_state(key_b)["status"] == "confirmation_pending"

            # Attempt 2 (+125s): hangs again -> 'waiting', attempts == 2
            confirm_hang_entered.clear()
            await clock.advance(125)
            t_conf2 = asyncio.create_task(pipe.run("news", snapshot))
            await confirm_hang_entered.wait()
            await clock.advance(20)
            out_conf2 = await t_conf2
            assert out_conf2.detail["reason"] == "work_time_budget_requeued"
            assert out_conf2.detail["requeued"] == 1

            # Attempt 3 (+125s, C3 + C6 + SC3): hits attempt cap -> atomic 'unavailable' + 'confirmation_unavailable'!
            confirm_hang_entered.clear()
            await clock.advance(125)
            t_conf3 = asyncio.create_task(pipe.run("news", snapshot))
            await confirm_hang_entered.wait()
            await clock.advance(20)
            out_conf3 = await t_conf3
            assert out_conf3.status is JobStatus.FAILED
            assert out_conf3.detail["reason"] == "work_time_budget_exhausted"
            assert out_conf3.detail["requeued"] == 0
            with state.transaction() as conn:
                conf_b3 = conn.execute("SELECT * FROM research_confirmations WHERE work_key=?", (key_b,)).fetchone()
            assert conf_b3["status"] == "unavailable"
            wb3 = rstore.work_state(key_b)
            assert wb3["status"] == "confirmation_unavailable"
            assert wb3["retry_after_s"] is None
            assert wb3["thesis_id"] is not None
            assert json.loads(wb3["details_json"]) == {"reason": "work_time_budget"}
            assert rstore.due_confirmations(clock.now_utc() + timedelta(hours=1)) == []

            # Step 4 (C4 + C6 + SC3 expiry race): attempt 1 where now + 120s >= expires_at_s -> treated as cap case!
            story_c = make_story("ccc-exp-race", "CCC", clock.now_utc())
            key_c = pipe._story_key(story_c)
            c_claim = rstore.claim_work(key_c, "CCC", clock.now_utc())
            assert c_claim is not None
            th_c = ledger.record_thesis("CCC", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=key_c)
            # Expires in 60s (< 120s retry backoff)
            rstore.schedule_confirmation(
                key_c, "CCC", "pos-c", clock.now_utc(), clock.now_utc() + timedelta(seconds=60),
                {"thesis_id": th_c, "inputs": {}, "provider": "openai", "model": "gpt-6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": story_c.story_id},
            )
            claimed_c = rstore.claim_confirmation(key_c, clock.now_utc())
            assert claimed_c is not None and claimed_c["attempts"] == 1
            res_exp = rstore.requeue_expired_confirmation(
                ConfirmationClaim(key_c, 1, th_c), now=clock.now_utc(),
            )
            assert res_exp == "no_retry_before_expiry"
            with state.transaction() as conn:
                conf_c = conn.execute("SELECT status FROM research_confirmations WHERE work_key=?", (key_c,)).fetchone()
            assert conf_c["status"] == "unavailable"
            assert rstore.work_state(key_c)["status"] == "confirmation_unavailable"
            assert json.loads(rstore.work_state(key_c)["details_json"]) == {
                "reason": "work_time_budget_no_retry_before_expiry"
            }

            # Step 5 (C3 atomic rollback pin): if research_work thesis_id mismatches at cap, BOTH tables stay untouched!
            key_rb = "news:rollback-pin"
            rstore.claim_work(key_rb, "CCC", clock.now_utc())
            rstore.schedule_confirmation(
                key_rb, "CCC", "pos-c", clock.now_utc(), clock.now_utc() + timedelta(minutes=20),
                {"thesis_id": "th-real", "inputs": {}, "provider": "openai", "model": "gpt-6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": "rb"},
            )
            with state.transaction() as conn:
                conn.execute(
                    "UPDATE research_confirmations SET status='checking', attempts=3 WHERE work_key=?",
                    (key_rb,),
                )
            # Pass wrong thesis_id so research_work guard fails -> must roll back research_confirmations too!
            assert rstore.requeue_expired_confirmation(
                ConfirmationClaim(key_rb, 3, "th-wrong"), now=clock.now_utc(),
            ) == "unresolved"
            with state.transaction() as conn:
                rb_conf = conn.execute("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (key_rb,)).fetchone()
            assert rb_conf["status"] == "checking" and rb_conf["attempts"] == 3
            assert rstore.work_state(key_rb)["status"] == "confirmation_pending"

            # Step 6 (SC2 exit_confirmation thesis guard + C6 external cancel race):
            key_ec = "news:exit-conf-guard"
            rstore.claim_work(key_ec, "CCC", clock.now_utc())
            rstore.schedule_confirmation(
                key_ec, "CCC", "pos-c", clock.now_utc(), clock.now_utc() + timedelta(minutes=20),
                {"thesis_id": "th-ec", "inputs": {}, "provider": "openai", "model": "gpt-6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": "ec"},
            )
            rstore.claim_confirmation(key_ec, clock.now_utc())
            ledger.record_thesis("CCC", {"v": 1}, ThesisRole.EXIT_CONFIRMATION, source="openai/gpt", decision_id=key_ec)
            assert rstore.requeue_expired_confirmation(
                ConfirmationClaim(key_ec, 1, "th-ec"), now=clock.now_utc(),
            ) == "unresolved"
            with state.transaction() as conn:
                ec_conf = conn.execute("SELECT status FROM research_confirmations WHERE work_key=?", (key_ec,)).fetchone()
            assert ec_conf["status"] == "checking"

            # Step 7 (C6 + SC4 cancellation race during confirm_exit): colliding external cancel leaves 'checking'!
            await clock.advance(70)
            story_can = make_story("ccc-cancel-race", "CCC", clock.now_utc())
            key_can = pipe._story_key(story_can)
            rstore.claim_work(key_can, "CCC", clock.now_utc())
            th_can = ledger.record_thesis("CCC", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=key_can)
            rstore.schedule_confirmation(
                key_can, "CCC", "pos-c", clock.now_utc(), clock.now_utc() + timedelta(minutes=20),
                {
                    "thesis_id": th_can,
                    "inputs": make_confirm_inputs("CCC", clock.now_utc()),
                    "provider": "openai", "model": "gpt-6-luna",
                    "evidence_ids": [], "kind": "news", "story_id": story_can.story_id,
                },
            )
            mode["hang_confirm_sym"] = "CCC"
            confirm_hang_entered.clear()
            t_can = asyncio.create_task(pipe.run("news", snapshot))
            await confirm_hang_entered.wait()
            clock.mono_offset += 21
            t_can.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_can
            with state.transaction() as conn:
                can_conf = conn.execute("SELECT status FROM research_confirmations WHERE work_key=?", (key_can,)).fetchone()
            assert can_conf["status"] == "checking"

        state.close()

    asyncio.run(check())


def test_runtime_no_late_effect_after_cancellation_and_sibling_gather_exception(tmp_path):
    """L3, RN4, C5: runtime proof that cancelled story/confirm LLM calls and gather sibling exceptions leave zero late DB writes."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 11, 30, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        cal = OfflineCalendar(clock.now_et, open_market=True)

        # Part A (RN4): Real ResearchSources.securities() (:774 asyncio.gather) where child 1 raises while sibling finishes later
        sibling_finished = asyncio.Event()

        async def failing_company(symbol: str):
            raise RuntimeError("company_boom")

        async def slow_quotes(symbols, **kw):
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            sibling_finished.set()
            return {sym: SimpleNamespace(price=Decimal("100"), as_of=clock.now_utc()) for sym in symbols}

        real_sources = ResearchSources(
            SimpleNamespace(get_quotes=slow_quotes),
            SimpleNamespace(),
            list_universe=lambda: asyncio.sleep(0, result=("AAPL",)),
            fetch_company=failing_company,
            fetch_releases=lambda syms, now: asyncio.sleep(0, result=()),
            asset_for=lambda sym: None,
            health=SimpleNamespace(record_success=lambda *a, **kw: None, record_failure=lambda *a, **kw: None),
        )
        with pytest.raises(RuntimeError, match="company_boom"):
            await real_sources.securities(("AAPL",), clock.now_utc())
        await sibling_finished.wait()
        with state.transaction() as conn:
            for tbl in ("research_work", "theses", "order_intents", "research_pending_buys", "research_confirmations"):
                assert conn.execute(f"SELECT COUNT(*) AS n FROM {tbl}").fetchone()["n"] == 0

        # Part B (L3, RN4, C5): Cancelled story refresh_entry_inputs / evaluate AND cancelled confirm_exit -> zero late writes!
        story = make_story("late-pin-1", "AAPL", clock.now_utc())
        in_transport = asyncio.Event()
        unwound = asyncio.Event()

        async def cancellable_endpoint(request: httpx.Request) -> httpx.Response:
            if "perplexity" in str(request.url):
                return httpx.Response(503)
            in_transport.set()
            try:
                await asyncio.Event().wait()
            finally:
                unwound.set()

        class PinSources:
            async def universe(self, now):
                return ("AAPL",)

            async def news(self, symbols, now):
                await clock.advance(130)
                return (story,)

            async def securities(self, symbols, now, **kw):
                return {"AAPL": make_security("AAPL", now)}

        async with httpx.AsyncClient(transport=httpx.MockTransport(cancellable_endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, PinSources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            key = pipe._story_key(story)
            task = asyncio.create_task(pipe.run("news"))
            await in_transport.wait()
            await clock.advance(20)
            out = await await_done(task)
            assert unwound.is_set()
            assert out.detail["reason"] == "work_time_budget_requeued"
            snap_work = dict(rstore.work_state(key))
            # Let event loop cycle 10 turns to prove nothing writes late for key
            for _ in range(10):
                await asyncio.sleep(0)
            assert dict(rstore.work_state(key)) == snap_work
            with state.transaction() as conn:
                assert conn.execute("SELECT COUNT(*) AS n FROM theses WHERE decision_id=?", (key,)).fetchone()["n"] == 0
                assert conn.execute("SELECT COUNT(*) AS n FROM order_intents WHERE dedupe_key=?", (key,)).fetchone()["n"] == 0

            # Part C (C5): Extend cancellation, conservative LLM spend, and no-late-effect pin through confirm_exit -> llm.complete!
            in_transport.clear()
            unwound.clear()
            holding = Holding(
                "AAPL", Decimal("5"), Decimal("5"), Decimal("100"), Decimal("100"), True,
                Decimal("500"), Decimal("500"), meta=PositionMeta("pos-pin", "AAPL", opened_at=clock.now_utc()),
            )
            snap_hold = SimpleNamespace(holdings=(holding,))
            ckey = "news:confirm-late-pin"
            rstore.claim_work(ckey, "AAPL", clock.now_utc())
            th_hold = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=ckey)
            rstore.schedule_confirmation(
                ckey, "AAPL", "pos-pin", clock.now_utc(), clock.now_utc() + timedelta(minutes=25),
                {
                    "thesis_id": th_hold,
                    "inputs": make_confirm_inputs("AAPL", clock.now_utc()),
                    "provider": "openai", "model": "gpt-6-luna",
                    "evidence_ids": [], "kind": "news", "story_id": "confirm-pin",
                },
            )
            with state.transaction() as conn:
                spend_before = conn.execute("SELECT COUNT(*) AS n FROM research_usage").fetchone()["n"]

            class EmptyNewsSources:
                async def universe(self, now):
                    return ("AAPL",)

                async def news(self, symbols, now):
                    return ()

                async def securities(self, symbols, now, **kw):
                    return {"AAPL": make_security("AAPL", now)}

            cfg_c5 = make_settings(
                RESEARCH_PROVIDER_ORDER=("openai", "perplexity"),
                PERPLEXITY_API_KEY="fixture-pplx",
                RESEARCH_PERPLEXITY_CONFIRM_MODEL="",
            )

            async def fail_advance(_err) -> None:
                await clock.advance(130)

            analyst_c5 = Analyst(
                LLMClient(cfg_c5, client=http, spend=rstore, on_failure=fail_advance, now=clock.now_utc),
            )
            pipe_c5 = ResearchPipeline(
                cfg_c5, ledger, cal, analyst_c5, rstore, EmptyNewsSources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            tc5 = asyncio.create_task(pipe_c5.run("news", snap_hold))
            await in_transport.wait()
            await clock.advance(20)
            out_c5 = await tc5
            assert unwound.is_set()
            assert out_c5.detail["reason"] == "work_time_budget_requeued"
            with state.transaction() as conn:
                spend_after = conn.execute(
                    "SELECT COUNT(*) AS n FROM research_usage WHERE settled_microusd IS NULL AND reserved_microusd > 0",
                ).fetchone()["n"]
                conf_snap = dict(conn.execute("SELECT * FROM research_confirmations WHERE work_key=?", (ckey,)).fetchone())
            assert spend_after > 0 and spend_before >= 1
            assert conf_snap["status"] == "waiting"
            for _ in range(10):
                await asyncio.sleep(0)
            with state.transaction() as conn:
                assert dict(conn.execute("SELECT * FROM research_confirmations WHERE work_key=?", (ckey,)).fetchone()) == conf_snap
                assert conn.execute(
                    "SELECT COUNT(*) AS n FROM theses WHERE decision_id=? AND role='exit_confirmation'", (ckey,),
                ).fetchone()["n"] == 0
                assert conn.execute("SELECT COUNT(*) AS n FROM order_intents WHERE dedupe_key=?", (ckey,)).fetchone()["n"] == 0

        state.close()

    asyncio.run(check())


def test_scheduler_regime_boundary_admission_stamp_close_recheck_and_1500s_latch(tmp_path, monkeypatch):
    """RN5a, K-b, SN-g, SC5: regime boundary/catchup rules, admission-only stamp, after-close lock recheck, 1500s single latch."""
    async def check():
        loop = asyncio.get_running_loop()
        # Start at 09:32:50 ET — 10s before a 180s slot boundary (09:33:00 ET)!
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 9, 32, 50, tzinfo=ET))
        busy = True
        regime_runs: list[datetime] = []
        news_runs: list[datetime] = []

        stub_research = SimpleNamespace(
            analysis_busy=lambda: busy,
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            run=lambda kind, *a, **kw: asyncio.sleep(0, result=news_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)),
        )
        sched, sched_cal, alerts_log = build_offline_scheduler(tmp_path, monkeypatch, clock, research=stub_research)
        monkeypatch.setattr(
            sched, "_check_for_market_event",
            lambda: asyncio.sleep(0, result=regime_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)),
        )
        monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
        monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)

        try:
            # 1. K-b: Tick at 09:32:50 ET fires market_regime; tick 10s later at 09:33:00 ET crosses slot bucket
            #    boundary but MUST NOT fire market_regime again (<180s)!
            await sched._tick(clock.now_et)
            if "market_regime" in sched._job_tasks:
                await sched._job_tasks["market_regime"]
                await sched._collect_finished_jobs()
            assert len(regime_runs) == 1

            await clock.advance(10)  # 09:33:00 ET — new 180s slot bucket, only 10s elapsed!
            await sched._tick(clock.now_et)
            assert "market_regime" not in sched._job_tasks
            assert len(regime_runs) == 1

            # 2. K-b: At +180s (09:35:50 ET), if catchup is active, market_regime is excluded AND does NOT replay 30s later!
            await clock.advance(170)  # 09:35:50 ET (180s since 09:32:50)
            catchup_gate = asyncio.Event()
            sched._job_tasks["catchup"] = asyncio.create_task(catchup_gate.wait())
            await sched._tick(clock.now_et)
            assert "market_regime" not in sched._job_tasks
            assert len(regime_runs) == 1
            catchup_gate.set()
            await sched._job_tasks.pop("catchup")
            await clock.advance(30)  # 09:36:20 ET — catchup done, missed slot must NOT replay!
            await sched._tick(clock.now_et)
            assert "market_regime" not in sched._job_tasks
            assert len(regime_runs) == 1

            # 3. SC5: Advance across MANY ticks past 1500s while busy=True -> latches AT MOST ONCE!
            # Episode started at 09:32:50 ET; advance to 09:58:00 ET (>1500s) then tick 6 more times every 30s!
            await clock.advance(1300)  # now >1510s deferred
            for _ in range(6):
                await sched._tick(clock.now_et)
                await clock.advance(30)

            with sched.store.transaction() as conn:
                def_rows = conn.execute(
                    "SELECT status, attempts, detail_json FROM job_runs WHERE job='live_news_deferral'",
                ).fetchall()
            assert len(def_rows) == 1
            assert def_rows[0]["status"] == JobStatus.FAILED.value
            assert def_rows[0]["attempts"] == 1
            assert json.loads(def_rows[0]["detail_json"])["reason"] == "deferral_bound_exceeded"
            bound_events = [
                ev for ev in sched.journal.read()
                if ev.get("kind") == "research.news_deferral" and ev.get("status") == "bound_exceeded"
            ]
            assert len(bound_events) == 1

            # 4. RN5a admission-only stamp: when busy=False, if current window_key is already DONE, _schedule_job
            #    returns False and _last_news_at MUST NOT be stamped!
            busy = False
            cur_slot = str(int(clock.now_et.timestamp()) // sched_mod.NEWS_SECONDS)
            cur_wkey = f"{clock.now_et.date().isoformat()}:{cur_slot}"
            sched.ledger.start_job("live_news", cur_wkey)
            sched.ledger.finish_job("live_news", cur_wkey, JobStatus.DONE)
            await sched._tick(clock.now_et)
            assert sched._last_news_at is None
            assert sched._news_deferral is not None  # Still waiting for actual launch!

            # Advance to next 180s window -> live_news launches, stamps _last_news_at, and resets _news_deferral!
            await clock.advance(180)
            await sched._tick(clock.now_et)
            assert sched._last_news_at == clock.now_et
            assert sched._news_deferral is None
            if "live_news" in sched._job_tasks:
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

            # 5. SN-g: Same-day CLOSED tick keeps the deferral episode present and unchanged; normal ET
            #    day-key rollover clears it before any next-session admission or launch (cannot carry overnight).
            busy = True
            await clock.advance(180)
            await sched._tick(clock.now_et)
            assert sched._news_deferral is not None
            await clock.advance(1400)  # 1400s deferred before close
            ep_ref_before_close = sched._news_deferral
            ep_val_before_close = replace(sched._news_deferral)
            news_runs_before_close = len(news_runs)
            alerts_before_rollover = len(alerts_log)
            sched_cal.state = MarketState(MarketStatus.CLOSED, MarketSource.LIVE, sched_cal.session)
            await sched._tick(clock.now_et)
            assert sched._news_deferral is ep_ref_before_close
            assert sched._news_deferral == ep_val_before_close
            assert len(news_runs) == news_runs_before_close

            next_session_open = datetime(2026, 11, 30, 9, 35, tzinfo=ET)
            await clock.advance((next_session_open - clock.now_et).total_seconds())
            busy = False
            sched_cal = OfflineCalendar(next_session_open, open_market=True)
            sched.calendar = sched_cal
            seen_before_next_session_drive: list[object] = []
            orig_drive_live_news = sched._drive_live_news

            async def _spy_drive_live_news(now_arg, day_arg, wkey_arg):
                seen_before_next_session_drive.append(sched._news_deferral)
                return await orig_drive_live_news(now_arg, day_arg, wkey_arg)

            sched._drive_live_news = _spy_drive_live_news
            try:
                await sched._tick(clock.now_et)
            finally:
                sched._drive_live_news = orig_drive_live_news
            assert seen_before_next_session_drive == [None]
            assert sched._news_deferral is None
            assert len(alerts_log) == alerts_before_rollover
            with sched.store.transaction() as conn:
                carried_rows = conn.execute(
                    "SELECT 1 FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                    (ep_val_before_close.first_window,),
                ).fetchall()
            assert carried_rows == []
            for job_name in ("market_regime", "live_news"):
                if job_name in sched._job_tasks:
                    await sched._job_tasks[job_name]
            await sched._collect_finished_jobs()
            assert len(news_runs) == news_runs_before_close + 1

            # 6. RN5a after-close re-check inside ResearchPipeline.run("news") when lock wait crosses 16:00 ET close!
            cfg = make_settings()
            p_state = StateStore(tmp_path / "close_pipe.db", sched.journal, clock=clock.now_utc)
            p_rstore = ResearchStore(p_state, cfg)
            p_state.open()
            p_ledger = make_ledger(p_state, sched.journal, clock)
            p_gate = ResearchGate(p_ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
            # Set clock to 15:59:30 ET (30s before close)
            clock.now_et = datetime(2026, 11, 27, 15, 59, 30, tzinfo=ET)
            p_cal = OfflineCalendar(clock.now_et, open_market=True)
            hold_lock = asyncio.Event()
            holder_in = asyncio.Event()
            news_fetched = False

            class CloseSources:
                async def universe(self, now):
                    return ("AAPL",)

                async def releases(self, symbols, now):
                    holder_in.set()
                    await hold_lock.wait()
                    return ()

                async def news(self, symbols, now):
                    nonlocal news_fetched
                    news_fetched = True
                    return ()

                async def securities(self, symbols, now, **kw):
                    return {}

            real_pipe = ResearchPipeline(
                cfg, p_ledger, p_cal, SimpleNamespace(), p_rstore, CloseSources(), p_gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            t_hold = asyncio.create_task(real_pipe.run("earnings"))
            await holder_in.wait()
            t_news = asyncio.create_task(real_pipe.run("news"))
            await asyncio.sleep(0)
            # Cross 16:00 ET close while news is waiting on _analysis_lock!
            await clock.advance(45)  # 16:00:15 ET
            hold_lock.set()
            await t_hold
            close_out = await t_news
            assert close_out.status is JobStatus.SKIPPED
            assert close_out.detail == {"reason": "regular_session_unavailable"}
            assert news_fetched is False
            p_state.close()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_risk1_sec1_news_trusted_session_gate_stale_halt_close_and_direct_is_open(tmp_path, monkeypatch):
    """Risk 1 + SEC-1 + Lead A/C: direct calendar.is_open, stale >60s vs close, no _recover on SKIPPED, single skip alert, direct enqueue."""
    from stock_agent.alerts import AlertService
    from stock_agent.market_calendar import MarketCalendar

    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 11, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        holding = Holding(
            "AAPL", Decimal("5"), Decimal("5"), Decimal("100"), Decimal("100"), True,
            Decimal("500"), Decimal("500"), meta=PositionMeta("pos-aapl", "AAPL", opened_at=clock.now_utc()),
        )
        ledger = make_ledger(state, journal, clock, holdings=(holding,))
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)

        # (a) Fail-closed if calendar lacks .is_open (no getattr/callable fallback)
        cal_missing = SimpleNamespace(
            session_on=lambda d: Session(
                d, datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET),
                datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET),
            ),
            next_session=lambda _: None,
        )
        pipe_missing = ResearchPipeline(
            cfg, ledger, cal_missing, SimpleNamespace(), rstore, SimpleNamespace(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
        )
        with pytest.raises(AttributeError):
            await pipe_missing.run("news")

        # Seed a real unqueued 'proposed' row + option idea so any _recover() call would be visible!
        seed_sess = Session(
            clock.now_et.date(),
            datetime(2026, 11, 27, 9, 30, tzinfo=ET),
            datetime(2026, 11, 27, 16, 0, tzinfo=ET),
        )
        seed_key = "news:seeded-proposal"
        rstore.claim_work(seed_key, "AAPL", clock.now_utc())
        seed_th = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=seed_key)
        seed_intent = ResearchPipeline._intent(
            seed_key, "AAPL", "sell", "pos-aapl", (seed_th,), Decimal("100"), ("ev-1",), "news", seed_sess,
        )
        rstore.record_proposal(seed_key, seed_th, seed_intent)
        proposal_before = dict(rstore.work_state(seed_key))

        # (b) Real MarketCalendar where live state goes stale (>60s) DURING scheduled open hours (11:01:05 ET)
        broker_clock_open = True
        next_sess_open = datetime(2026, 11, 30, 9, 30, tzinfo=ET)

        async def get_clock():
            return SimpleNamespace(
                is_open=broker_clock_open,
                timestamp=clock.now_et,
                next_open=next_sess_open,
                next_close=seed_sess.closes_at,
            )

        async def get_calendar(start, end):
            days = []
            cur = start
            while cur <= end:
                if cur.weekday() < 5:
                    days.append(SimpleNamespace(date=cur, open="09:30", close="16:00"))
                cur += timedelta(days=1)
            return days

        real_cal = MarketCalendar(
            SimpleNamespace(get_clock=get_clock, get_calendar=get_calendar),
            tmp_path / "cal_cache.json",
            now=clock.now_utc,
        )
        await real_cal.refresh()
        assert real_cal.is_open(clock.now_et) is True

        news_fetches = 0
        hold_evt = asyncio.Event()
        in_holder = asyncio.Event()

        class GuardSources:
            async def universe(self, now):
                if in_holder.is_set():
                    nonlocal news_fetches
                    news_fetches += 1
                    return ("AAPL",)
                in_holder.set()
                await hold_evt.wait()
                return ()

            async def releases(self, symbols, now):
                return ()

            async def news(self, symbols, now):
                nonlocal news_fetches
                news_fetches += 1
                return ()

            async def securities(self, symbols, now, **kw):
                return {}

        pipe = ResearchPipeline(
            cfg, ledger, real_cal, SimpleNamespace(), rstore, GuardSources(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
        )
        sched, _, _ = build_offline_scheduler(tmp_path / "sched", monkeypatch, clock, research=pipe)
        skipped_alerts: list[tuple[str, str]] = []
        alert_svc = AlertService(journal=sched.journal, clock=clock.now_utc)
        monkeypatch.setattr(
            alert_svc, "alert_skipped_cycle",
            lambda job, reason: skipped_alerts.append((job, reason)),
        )
        sched.alerts = alert_svc
        sched.ledger = ledger
        sched.store = state
        sched.calendar = real_cal

        try:
            # Hold analysis lock for 65s (>60s live-state freshness ceiling) while still mid-session (11:01:05 ET)!
            t_hold = asyncio.create_task(pipe.run("earnings"))
            await in_holder.wait()
            wkey_stale = f"{clock.now_et.date().isoformat()}:{int(clock.now_et.timestamp()) // sched_mod.NEWS_SECONDS}"
            scheduled_ok = sched._schedule_job("live_news", wkey_stale, sched._run_news_slot, timeout=305)
            assert "live_news" in sched._job_tasks
            await asyncio.sleep(0)
            await clock.advance(65)  # 11:01:05 ET: scheduled bounds OPEN, but live state is 65s old -> stale!
            assert seed_sess.opens_at <= clock.now_utc() < seed_sess.closes_at
            assert real_cal.is_open(clock.now_et) is False
            hold_evt.set()
            await t_hold
            await sched._job_tasks["live_news"]
            await sched._collect_finished_jobs()

            stale_job = ledger.job_status("live_news", wkey_stale)
            assert stale_job is not None and stale_job.status is JobStatus.SKIPPED
            assert scheduled_ok is True
            assert stale_job.detail == {"reason": "regular_session_unavailable"}
            assert stale_job.eligible_retry_at is None
            assert skipped_alerts == [("live_news", "regular_session_unavailable")]
            assert news_fetches == 0
            assert ledger.due_intents(now=clock.now_utc()) == []
            assert dict(rstore.work_state(seed_key)) == proposal_before
            # Same window_key is NOT re-admitted immediately
            assert sched._schedule_job("live_news", wkey_stale, sched._run_news_slot, timeout=305) is False

            # Also verify intraday halt (fresh observation with is_open=False mid-session) -> same SKIPPED contract
            broker_clock_open = False
            await real_cal.refresh()
            assert real_cal.is_open(clock.now_et) is False
            halt_out = await pipe.run("news")
            assert halt_out.status is JobStatus.SKIPPED
            assert halt_out.detail == {"reason": "regular_session_unavailable"}
            assert halt_out.intents == () and halt_out.option_candidates == ()
            assert news_fetches == 0

            # (c) Distinct scheduled-close case (16:00:01 ET even with a calendar reporting is_open=True)
            cal_close_only = SimpleNamespace(
                session_on=lambda _: seed_sess,
                next_session=lambda _: None,
                is_open=lambda _: True,
            )
            clock_after = datetime(2026, 11, 27, 16, 0, 1, tzinfo=ET).astimezone(UTC)
            pipe_close = ResearchPipeline(
                cfg, ledger, cal_close_only, SimpleNamespace(), rstore, GuardSources(), gate,
                clock=lambda: clock_after, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            close_out = await pipe_close.run("news")
            assert close_out.status is JobStatus.SKIPPED
            assert close_out.detail == {"reason": "regular_session_unavailable"}
            assert close_out.intents == () and news_fetches == 0

            # (d) Next eligible open window proceeds normally AND enqueues proposal directly via finish_job without replay!
            broker_clock_open = True
            await clock.advance(180)
            await real_cal.refresh()
            assert real_cal.is_open(clock.now_et) is True
            wkey_next = f"{clock.now_et.date().isoformat()}:{int(clock.now_et.timestamp()) // sched_mod.NEWS_SECONDS}"
            assert sched._schedule_job("live_news", wkey_next, sched._run_news_slot, timeout=305) is True
            await sched._job_tasks["live_news"]
            await sched._collect_finished_jobs()
            next_job = ledger.job_status("live_news", wkey_next)
            assert next_job is not None and next_job.status is JobStatus.DONE
            assert [i.dedupe_key for i in ledger.due_intents(now=clock.now_utc())] == [seed_key]
            # Subsequent run returns empty intents (already enqueued directly, no duplicate replay)
            assert (await pipe.run("news")).intents == ()
        finally:
            await sched._cleanup()
            state.close()

    asyncio.run(check())


def test_risk2_sec5c_news_post_close_horizon_no_claims_and_fresh_lock_snapshot(tmp_path, monkeypatch):
    """Risk 2 + SEC-5c: fresh local ledger.snapshot() at lock acquisition; zero new claims after session.closes_at."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 15, 58, 30, tzinfo=ET))
        cfg = make_settings(PERPLEXITY_API_KEY="")
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()

        # Real Ledger.snapshot() (NOT monkeypatched!) seeded with pre-wait empty reconciled snapshot!
        ledger = Ledger(state, journal, clock=clock.now_utc)
        ledger._snapshot = make_book(clock.now_utc(), ())
        cal = OfflineCalendar(clock.now_et, open_market=True)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)

        story_1 = make_story("close-cross-1", "NVDA", clock.now_utc())
        story_2 = make_story("close-cross-2", "MSFT", clock.now_utc())
        indirect_1 = NewsEvent("AMD", "ind-1", story_2.evidence, 8, issuer_specific=False)
        indirect_2 = NewsEvent("AMD", "ind-2", story_2.evidence, 8, issuer_specific=False)

        seen_held_at_live_news: list[tuple[str, ...]] = []
        hold_lock = asyncio.Event()
        holder_started = asyncio.Event()
        cross_close_in_fetch = False

        class Sources:
            async def universe(self, now):
                if not holder_started.is_set():
                    holder_started.set()
                    await hold_lock.wait()
                    return ()
                return ("NVDA", "MSFT", "AMD")

            async def releases(self, symbols, now):
                return ()

            async def live_news(self, held_syms, focus_syms, universe_syms, now):
                seen_held_at_live_news.append(tuple(held_syms))
                if cross_close_in_fetch:
                    clock.now_et = datetime(2026, 11, 27, 16, 0, 5, tzinfo=ET)
                    return (story_1, story_2, indirect_1, indirect_2)
                return (story_1, story_2)

            async def securities(self, symbols, now, **kw):
                return {s: make_security(s, now) for s in symbols}

        def endpoint(request):
            body = json.loads(request.content)
            # Story 1 evaluation crosses 16:00 ET close while returning EXIT_PROPOSED -> must NOT schedule/claim confirm
            clock.now_et = datetime(2026, 11, 27, 16, 0, 2, tzinfo=ET)
            if body["model"] == "gpt-5.6-luna":
                val = {"symbol": "NVDA", "verdict": "CONFIRM_BREAK", "conviction": 8,
                       "reason": "Confirmed", "evidence_ids": [story_1.evidence.evidence_id]}
                return httpx.Response(200, json=openai_response_json(body["model"], val))
            val = draft_payload("NVDA", story_1.evidence.evidence_id, direction="EXIT_PROPOSED", conviction=9, held=True)
            return httpx.Response(200, json=openai_response_json(body["model"], val, grounded_url=story_1.evidence.url))

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore, Sources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            sched, _, _ = build_offline_scheduler(tmp_path / "sched", monkeypatch, clock, research=pipe)
            sched.ledger = ledger
            sched.store = state
            # Forbid any broker call during _run_news_slot / ledger.snapshot()!
            sched.broker = SimpleNamespace(
                close=lambda: asyncio.sleep(0),
                get_account=lambda: (_ for _ in ()).throw(AssertionError("unexpected broker call")),
                get_positions=lambda: (_ for _ in ()).throw(AssertionError("unexpected broker call")),
                get_orders=lambda **kw: (_ for _ in ()).throw(AssertionError("unexpected broker call")),
            )

            try:
                # (a) Start lock holder; dispatch _run_news_slot BEFORE NVDA position exists in ledger!
                t_hold = asyncio.create_task(pipe.run("earnings"))
                await holder_started.wait()
                t_slot = asyncio.create_task(sched._run_news_slot())
                await asyncio.sleep(0)

                # Update reconciled snapshot WHILE _run_news_slot is waiting on _analysis_lock!
                nvda_holding = Holding(
                    "NVDA", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
                    Decimal("1000"), Decimal("1000"),
                    meta=PositionMeta("pos-nvda", "NVDA", opened_at=clock.now_utc()),
                )
                await clock.advance(10)  # 15:58:40 ET
                ledger._snapshot = make_book(clock.now_utc(), (nvda_holding,))
                hold_lock.set()
                await t_hold
                out_a = await t_slot
                assert out_a.status is JobStatus.DONE
                # Proof _run_news_slot read fresh holdings AT lock acquisition (not stale pre-wait empty book)!
                assert seen_held_at_live_news == [("NVDA",)]
                # Story 1 crossed 16:00 ET during evaluation -> finished live_session_closed, story_2 NEVER claimed!
                assert rstore.work_state(pipe._story_key(story_1))["status"] == "no_action"
                assert rstore.work_state(pipe._story_key(story_2)) is None

                # (b) Rewind to 15:59:50 ET with cross_close_in_fetch=True -> live_news crosses close during fetch:
                #     zero indirect-news-skip claims and zero story claims!
                clock.now_et = datetime(2026, 11, 27, 15, 59, 50, tzinfo=ET)
                ledger._snapshot = make_book(clock.now_utc(), (nvda_holding,))
                cross_close_in_fetch = True
                out_b = await pipe.run("news")
                assert out_b.status is JobStatus.DONE
                assert rstore.work_state(pipe._story_key(story_2)) is None
                skip_rows = state.query("SELECT work_key FROM research_work WHERE work_key LIKE 'indirect-news-skip:%'")
                assert skip_rows == []

                # Also verify due confirmation is NOT claimed if clock crosses close before _confirm claims it!
                clock.now_et = datetime(2026, 11, 27, 15, 59, 55, tzinfo=ET)
                ledger._snapshot = make_book(clock.now_utc(), (nvda_holding,))
                pre_key = "news:pre-waiting-conf"
                rstore.claim_work(pre_key, "NVDA", clock.now_utc())
                th_nvda = ledger.record_thesis("NVDA", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=pre_key)
                rstore.schedule_confirmation(
                    pre_key, "NVDA", "pos-nvda", clock.now_utc() - timedelta(seconds=5),
                    clock.now_utc() + timedelta(minutes=20),
                    {"thesis_id": th_nvda, "inputs": make_confirm_inputs("NVDA", clock.now_utc()),
                     "provider": "openai", "model": "gpt-5.6-luna", "evidence_ids": [], "kind": "news", "story_id": "s0"},
                )
                # Advance clock past close right as due_confirmations is iterated via _confirm session guard
                clock_seq = [
                    datetime(2026, 11, 27, 15, 59, 55, tzinfo=ET).astimezone(UTC),  # now_in_lock (open)
                    datetime(2026, 11, 27, 15, 59, 55, tzinfo=ET).astimezone(UTC),  # _run now
                    datetime(2026, 11, 27, 16, 0, 1, tzinfo=ET).astimezone(UTC),    # post-close before _confirm!
                ]
                pipe.clock = lambda: clock_seq.pop(0) if clock_seq else datetime(2026, 11, 27, 16, 0, 1, tzinfo=ET).astimezone(UTC)
                out_c = await pipe.run("news")
                assert out_c.status is JobStatus.DONE
                conf_row = state.query("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (pre_key,))[0]
                assert conf_row["status"] == "waiting" and conf_row["attempts"] == 0

                # Risk Term A: when a confirmation IS admitted before close (15:59:55 ET) and completes across 16:00 ET
                # inside a normal completed scheduled job, finish_job enqueues the next-session SELL proposal DIRECTLY
                # without waiting for a next-open replay!
                clock.now_et = datetime(2026, 11, 27, 15, 59, 55, tzinfo=ET)
                pipe.clock = clock.now_utc
                ledger._snapshot = make_book(clock.now_utc(), (nvda_holding,))
                direct_key = "news:admitted-preclose-confirm"
                rstore.claim_work(direct_key, "NVDA", clock.now_utc())
                th_dir = ledger.record_thesis("NVDA", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=direct_key)
                dir_inputs = make_confirm_inputs("NVDA", clock.now_utc())
                dir_inputs["evidence"] = [story_1.evidence.model_dump(mode="json")]
                dir_inputs["trigger_evidence_ids"] = [story_1.evidence.evidence_id]
                rstore.schedule_confirmation(
                    direct_key, "NVDA", "pos-nvda",
                    datetime(2026, 11, 27, 15, 58, tzinfo=ET).astimezone(UTC),
                    datetime(2026, 11, 27, 16, 20, tzinfo=ET).astimezone(UTC),
                    {"thesis_id": th_dir, "inputs": dir_inputs,
                     "provider": "openai", "model": "gpt-6-luna",
                     "evidence_ids": [story_1.evidence.evidence_id], "kind": "news", "story_id": "s-dir"},
                )
                wkey_dir = "2026-11-27:direct-sell-across-close"
                assert sched._schedule_job("live_news", wkey_dir, sched._run_news_slot, timeout=305) is True
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()
                dir_job = ledger.job_status("live_news", wkey_dir)
                assert dir_job is not None and dir_job.status is JobStatus.DONE
                ready_next = cal.next_sess.opens_at + timedelta(minutes=5)
                assert ledger.due_intents(now=ready_next - timedelta(seconds=1)) == []
                due_next = ledger.due_intents(now=ready_next)
                assert [i.dedupe_key for i in due_next] == [direct_key]
                assert due_next[0].position_id == "pos-nvda" and due_next[0].next_attempt_at == ready_next
                # Already enqueued directly on the first completed job -> next-open run needs zero replay!
                clock.now_et = datetime(2026, 11, 30, 9, 31, tzinfo=ET)
                cal.session = cal.next_sess
                ledger._snapshot = make_book(clock.now_utc(), (nvda_holding,))
                assert (await pipe.run("news")).intents == ()
            finally:
                await sched._cleanup()
                state.close()

    asyncio.run(check())


async def _await_timer_b(task: asyncio.Task):
    for _ in range(10):
        if task.done():
            return await task
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise AssertionError("live_news 150s timer B did not complete task")


def test_risk3_sec5a_swallowed_and_converted_cancellation_matrix_story_and_confirm(tmp_path):
    """Risk 3 + SEC-5a: {story, confirm} x {swallowed success, converted ProviderUnavailable} x {timer B, external cancel} + shutdown."""
    from stock_agent.llm_client import ProviderError, ProviderUnavailable

    async def run_cell(cell_dir: Path, *, target: str, behaviour: str, trigger: str):
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 30, tzinfo=ET))
        cfg = make_settings(PERPLEXITY_API_KEY="")
        journal = Journal(cell_dir / "journal", clock=clock.now_utc)
        state = StateStore(cell_dir / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        holding = Holding(
            "AAPL", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-1", "AAPL", opened_at=clock.now_utc()),
        )
        ledger = make_ledger(state, journal, clock, holdings=(holding,))
        cal = OfflineCalendar(clock.now_et, open_market=True)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        alerts_seen: list[tuple[str, str, str, str | None]] = []
        alert_sink = SimpleNamespace(
            alert=lambda sev, title, body, key=None: alerts_seen.append((sev, title, body, key))
        )
        shutting_down = False

        # Seed an already-committed proposal row so timer B cells prove earlier proposals ARE recovered,
        # while external/shutdown cancel cells prove _recover() is NOT called!
        prior_key = "news:committed-earlier"
        rstore.claim_work(prior_key, "NVDA", clock.now_utc())
        prior_th = ledger.record_thesis("NVDA", {"ok": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=prior_key)
        prior_intent = ResearchPipeline._intent(
            prior_key, "NVDA", "buy", None, (prior_th,), Decimal("100"), ("ev-p",), "news", cal.session,
        )
        rstore.record_proposal(prior_key, prior_th, prior_intent)

        story_main = make_story("cell-main", "AAPL", clock.now_utc())
        story_tail = make_story("cell-tail", "MSFT", clock.now_utc())
        conf_key = "news:cell-conf"
        if target == "confirm":
            rstore.claim_work(conf_key, "AAPL", clock.now_utc())
            th_c = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=conf_key)
            rstore.schedule_confirmation(
                conf_key, "AAPL", "pos-1", clock.now_utc() - timedelta(minutes=3),
                clock.now_utc() + timedelta(minutes=25),
                {"thesis_id": th_c, "inputs": make_confirm_inputs("AAPL", clock.now_utc()),
                 "provider": "openai", "model": "gpt-6-luna", "evidence_ids": [], "kind": "news", "story_id": "s-c"},
            )

        entered = asyncio.Event()
        real_analyst = Analyst(
            LLMClient(
                cfg,
                client=httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda req: httpx.Response(
                            200,
                            json=openai_response_json(
                                json.loads(req.content)["model"],
                                {"symbol": "AAPL", "verdict": "DISAGREE", "conviction": 8,
                                 "reason": "Hold intact", "evidence_ids": []}
                                if json.loads(req.content)["model"] == "gpt-5.6-luna"
                                else draft_payload(
                                    "AAPL", story_main.evidence.evidence_id,
                                    direction="EXIT_PROPOSED", conviction=9, held=True,
                                ),
                                grounded_url=None
                                if json.loads(req.content)["model"] == "gpt-5.6-luna"
                                else story_main.evidence.url,
                            ),
                        )
                    )
                ),
                spend=rstore,
                now=clock.now_utc,
            )
        )

        async def intercept_eval(*args, **kwargs):
            valid = await real_analyst.evaluate(*args, **kwargs)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if behaviour == "swallow":
                    return valid
                raise ProviderUnavailable(
                    (ProviderError("openai", "gpt-6-luna", "transport", code="secret provider diagnostic text"),),
                ) from None

        async def intercept_confirm(*args, **kwargs):
            valid = await real_analyst.confirm_exit(*args, **kwargs)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if behaviour == "swallow":
                    return valid
                raise ProviderUnavailable(
                    (ProviderError("openai", "gpt-5.6-luna", "transport", code="secret provider diagnostic text"),),
                ) from None

        analyst_stub = SimpleNamespace(
            evaluate=intercept_eval if target == "story" else real_analyst.evaluate,
            confirm_exit=intercept_confirm if target == "confirm" else real_analyst.confirm_exit,
        )

        class CellSources:
            async def universe(self, now):
                return ("AAPL", "MSFT")

            async def news(self, symbols, now):
                return (story_tail,) if target == "confirm" else (story_main, story_tail)

            async def securities(self, symbols, now, **kw):
                return {s: make_security(s, now) for s in symbols}

        pipe = ResearchPipeline(
            cfg, ledger, cal, analyst_stub, rstore, CellSources(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            alerts=alert_sink, shutting_down=lambda: shutting_down,
        )
        try:
            task = asyncio.create_task(pipe.run("news"))
            await entered.wait()
            theses_before = len(state.query("SELECT thesis_id FROM theses"))
            if trigger == "timer_b":
                await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
                out = await _await_timer_b(task)
                assert out.status is JobStatus.FAILED
                assert out.detail["reason"] == "work_time_budget_unresolved"
                assert out.detail["requeued"] == 0
                assert "secret provider" not in json.dumps(out.detail)
                # Earlier committed proposal recovered; tail story NEVER claimed; active claim untouched!
                assert [i.dedupe_key for i in out.intents] == [prior_key]
                assert rstore.work_state(pipe._story_key(story_tail)) is None
                assert len(state.query("SELECT thesis_id FROM theses")) == theses_before
                if target == "story":
                    st = rstore.work_state(pipe._story_key(story_main))
                    assert st["status"] == "started" and st["attempts"] == 1 and st["thesis_id"] is None
                else:
                    cf = state.query("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (conf_key,))[0]
                    assert cf["status"] == "checking" and cf["attempts"] == 1
                    assert rstore.work_state(conf_key)["status"] == "confirmation_pending"
                assert len(alerts_seen) == 1
                assert alerts_seen[0][3] == "news-expiry:work_time_budget_unresolved"
                assert alerts_seen[0][2] == "reason=work_time_budget_unresolved; see research.news_expiry journal."
            else:
                if trigger == "shutdown":
                    shutting_down = True
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                # External / shutdown cancel: NO CAS, NO finish_work/finish_confirmation, NO tail claim!
                assert rstore.work_state(pipe._story_key(story_tail)) is None
                assert len(state.query("SELECT thesis_id FROM theses")) == theses_before
                if target == "story":
                    st = rstore.work_state(pipe._story_key(story_main))
                    assert st["status"] == "started" and st["attempts"] == 1
                else:
                    cf = state.query("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (conf_key,))[0]
                    assert cf["status"] == "checking" and cf["attempts"] == 1
                    assert rstore.work_state(conf_key)["status"] == "confirmation_pending"
                assert alerts_seen == []
        finally:
            await real_analyst.close()
            state.close()

    idx = 0
    for target in ("story", "confirm"):
        for behaviour in ("swallow", "convert_provider_unavailable"):
            for trigger in ("timer_b", "external_cancel", "shutdown"):
                idx += 1
                asyncio.run(run_cell(tmp_path / f"cell_{idx}", target=target, behaviour=behaviour, trigger=trigger))


def test_risk4_sec2_sec3_active_marker_lifecycle_and_sticky_overlap_fault(tmp_path):
    """Risk 4 + SEC-2 + SEC-3 + polish: post-commit clear_active_confirm, normal-return clears, sticky overlap skips CAS."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 11, 0, tzinfo=ET))
        cfg = make_settings(PERPLEXITY_API_KEY="")
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        holding = Holding(
            "AAPL", Decimal("5"), Decimal("5"), Decimal("100"), Decimal("100"), True,
            Decimal("500"), Decimal("500"), meta=PositionMeta("pos-1", "AAPL", opened_at=clock.now_utc()),
        )
        ledger = make_ledger(state, journal, clock, holdings=(holding,))
        cal = OfflineCalendar(clock.now_et, open_market=True)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        alerts_seen: list[tuple[str, str, str, str | None]] = []
        alert_sink = SimpleNamespace(
            alert=lambda sev, title, body, key=None: alerts_seen.append((sev, title, body, key))
        )

        # (a) Prove active_confirm stays set THROUGH the commit transaction in _confirm (NOT cleared pre-tx!),
        #     AND story -> trailing await -> confirmation in same slot keeps at most ONE active marker!
        conf_key = "news:confirm-tx-window"
        rstore.claim_work(conf_key, "AAPL", clock.now_utc())
        th_id = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=conf_key)
        rstore.schedule_confirmation(
            conf_key, "AAPL", "pos-1", clock.now_utc() - timedelta(minutes=3),
            clock.now_utc() + timedelta(minutes=25),
            {"thesis_id": th_id, "inputs": make_confirm_inputs("AAPL", clock.now_utc()),
             "provider": "openai", "model": "gpt-6-luna", "evidence_ids": [], "kind": "news", "story_id": "s1"},
        )
        story_msft = make_story("story-normal-clear", "MSFT", clock.now_utc())
        seen_during_tx: list[tuple[object, object]] = []
        captured_states: list[object] = []

        def endpoint(req):
            body = json.loads(req.content)
            if body["model"] == "gpt-5.6-luna":
                return httpx.Response(
                    200,
                    json=openai_response_json(
                        body["model"],
                        {"symbol": "AAPL", "verdict": "DISAGREE", "conviction": 8,
                         "reason": "Hold intact", "evidence_ids": []},
                    ),
                )
            return httpx.Response(
                200,
                json=openai_response_json(
                    body["model"],
                    draft_payload("MSFT", story_msft.evidence.evidence_id, direction="BUY", conviction=8),
                    grounded_url=story_msft.evidence.url,
                ),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst, rstore,
                SimpleNamespace(universe=lambda now: asyncio.sleep(0, result=("AAPL", "MSFT")),
                                news=lambda syms, now: asyncio.sleep(0, result=(story_msft,)),
                                securities=lambda syms, now, **kw: asyncio.sleep(0, result={s: make_security(s, now) for s in syms})),
                gate, clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (),
                directives=lambda **_: {}, alerts=alert_sink,
            )
            orig_finish_conf = rstore.finish_confirmation
            orig_run = pipe._run

            async def spy_run(*args, **kwargs):
                captured_states.append(kwargs.get("news_state"))
                return await orig_run(*args, **kwargs)

            def spy_finish_confirmation(key, status, *, retry_at=None):
                ns_live = captured_states[-1]
                seen_during_tx.append((ns_live.active_work, ns_live.active_confirm))
                return orig_finish_conf(key, status, retry_at=retry_at)

            pipe._run = spy_run
            rstore.finish_confirmation = spy_finish_confirmation
            try:
                out_ok = await pipe.run("news")
            finally:
                pipe._run = orig_run
                rstore.finish_confirmation = orig_finish_conf

            assert out_ok.status is JobStatus.DONE
            # Inside the normal _confirm commit tx, active_confirm MUST still be populated and active_work None!
            assert len(seen_during_tx) == 1
            assert seen_during_tx[0][0] is None
            assert seen_during_tx[0][1] is not None and seen_during_tx[0][1].work_key == conf_key
            # After normal completion of both confirmation and story, BOTH active markers are None!
            ns_done = captured_states[-1]
            assert ns_done.active_work is None and ns_done.active_confirm is None

            # Also pin normal-return else-backstop when _review returns normally without hitting a commit branch
            unclaimed_story = make_story("already-done", "MSFT", clock.now_utc())
            rstore.claim_work(pipe._story_key(unclaimed_story), "MSFT", clock.now_utc())
            rstore.finish_work(pipe._story_key(unclaimed_story), "no_action", detail={"reason": "done"})
            out_noop = await pipe.run("news")
            assert out_noop.status is JobStatus.DONE
            assert captured_states[-1].active_work is None and captured_states[-1].active_confirm is None

            # (b) SEC-3 sticky overlap fault: set_active_confirm while active_work is set (and vice versa)
            cas_calls = 0
            orig_rw = rstore.requeue_expired_work
            orig_rc = rstore.requeue_expired_confirmation

            def forbid_rw(*a, **kw):
                nonlocal cas_calls
                cas_calls += 1
                return orig_rw(*a, **kw)

            def forbid_rc(*a, **kw):
                nonlocal cas_calls
                cas_calls += 1
                return orig_rc(*a, **kw)

            rstore.requeue_expired_work = forbid_rw
            rstore.requeue_expired_confirmation = forbid_rc
            try:
                ns_overlap1 = rp_mod._NewsRunState()
                wclaim = WorkClaim("news:work-open", "AAPL", clock.now_utc().isoformat(), 1)
                cclaim = ConfirmationClaim("news:conf-open", 1, "th-1")
                ns_overlap1.set_active_work(wclaim, make_story("ov1", "AAPL", clock.now_utc()))
                ns_overlap1.set_active_confirm(cclaim)
                assert ns_overlap1.active_work is not None  # NOT silently nulled!
                # Even if clear_active_work/clear_active_confirm are called later, overlap_fault is STICKY!
                ns_overlap1.clear_active_work()
                ns_overlap1.clear_active_confirm()
                alerts_seen.clear()
                out_ov1 = await pipe._handle_news_work_expiry(ns_overlap1, clean_expiry=True)
                assert out_ov1.status is JobStatus.FAILED
                assert out_ov1.detail["reason"] == "work_time_budget_unresolved"
                assert out_ov1.detail["requeued"] == 0
                assert cas_calls == 0
                assert ns_overlap1.overlap_fault is True
                assert len(alerts_seen) == 1
                # Security optional polish: work_key NOT in alert body or key; fixed dedupe key only!
                assert alerts_seen[0][2] == "reason=work_time_budget_unresolved; see research.news_expiry journal."
                assert alerts_seen[0][3] == "news-expiry:work_time_budget_unresolved"
                assert "news:work-open" not in alerts_seen[0][2]
                assert "news:work-open" not in alerts_seen[0][3]
                j_entries = [e for e in journal.read() if e.get("kind") == "research.news_expiry"]
                assert j_entries[-1]["work_key"] == "news:work-open"

                # Symmetric overlap: set_active_work while active_confirm is set!
                ns_overlap2 = rp_mod._NewsRunState()
                ns_overlap2.set_active_confirm(cclaim)
                ns_overlap2.set_active_work(wclaim, make_story("ov2", "AAPL", clock.now_utc()))
                assert ns_overlap2.overlap_fault is True
                assert ns_overlap2.active_confirm is not None
                out_ov2 = await pipe._handle_news_work_expiry(ns_overlap2, clean_expiry=True)
                assert out_ov2.detail["reason"] == "work_time_budget_unresolved"
                assert out_ov2.detail["requeued"] == 0
                assert cas_calls == 0
            finally:
                rstore.requeue_expired_work = orig_rw
                rstore.requeue_expired_confirmation = orig_rc
        state.close()

    asyncio.run(check())


def test_risk5_sec4_confirmation_b2_no_retry_before_expiry_and_scoped_symbol_block(tmp_path):
    """Risk 5 (B2) + SEC-4: atomic terminal confirmation+work with distinct reason, original-expiry block, scoped exclusion."""
    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 12, 0, tzinfo=ET))
        cfg = make_settings(PERPLEXITY_API_KEY="")
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        holding_a = Holding(
            "AAPL", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-a", "AAPL", opened_at=clock.now_utc()),
        )
        holding_b = Holding(
            "MSFT", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-b", "MSFT", opened_at=clock.now_utc()),
        )
        holding_c = Holding(
            "NVDA", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
            Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-c", "NVDA", opened_at=clock.now_utc()),
        )
        ledger = make_ledger(state, journal, clock, holdings=(holding_a, holding_b, holding_c))
        cal = OfflineCalendar(clock.now_et, open_market=True)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)

        # Schedule confirmation on AAPL expiring in 200s -> when timer B fires at +150s, only 50s (<120s) remain!
        orig_expires = clock.now_utc() + timedelta(seconds=200)
        key_b2 = "news:b2-aapl-1"
        rstore.claim_work(key_b2, "AAPL", clock.now_utc())
        th_b2 = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=key_b2)
        assert rstore.reserve("req-b2-1", clock.now_utc(), 50_000, exit_work=True) is True
        rstore.schedule_confirmation(
            key_b2, "AAPL", "pos-a", clock.now_utc() - timedelta(minutes=3), orig_expires,
            {"thesis_id": th_b2, "inputs": make_confirm_inputs("AAPL", clock.now_utc()),
             "provider": "openai", "model": "gpt-5.6-luna", "evidence_ids": [], "kind": "news", "story_id": "s-b2"},
        )
        spend_before = rstore.available_budget(clock.now_utc())

        in_confirm = asyncio.Event()
        hang_confirm = True
        story_follow_1 = make_story("aapl-follow-before-exp", "AAPL", clock.now_utc() + timedelta(seconds=155))
        story_follow_2 = make_story("aapl-follow-after-exp", "AAPL", clock.now_utc() + timedelta(seconds=205))
        active_stories: tuple[NewsEvent, ...] = ()

        def endpoint(req):
            body = json.loads(req.content)
            if body["model"] == "gpt-5.6-luna":
                return httpx.Response(
                    200,
                    json=openai_response_json(
                        body["model"],
                        {"symbol": "AAPL", "verdict": "DISAGREE", "conviction": 7,
                         "reason": "Hold", "evidence_ids": []},
                    ),
                )
            sym = "AAPL"
            ev_id = active_stories[0].evidence.evidence_id
            url = active_stories[0].evidence.url
            return httpx.Response(
                200,
                json=openai_response_json(
                    body["model"],
                    draft_payload(sym, ev_id, direction="EXIT_PROPOSED", conviction=9, held=True),
                    grounded_url=url,
                ),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            real_analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))

            async def confirm_switch(*a, **kw):
                if hang_confirm:
                    in_confirm.set()
                    await asyncio.Event().wait()
                return await real_analyst.confirm_exit(*a, **kw)

            analyst_stub = SimpleNamespace(evaluate=real_analyst.evaluate, confirm_exit=confirm_switch)

            class DynSources:
                async def universe(self, now):
                    return ("AAPL", "MSFT", "NVDA")

                async def news(self, symbols, now):
                    return active_stories

                async def securities(self, symbols, now, **kw):
                    return {s: make_security(s, now) for s in symbols}

            pipe = ResearchPipeline(
                cfg, ledger, cal, analyst_stub, rstore, DynSources(), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )

            # 1. Attempt 1 expires on Timer B at +150s with only 50s (<120s) before orig_expires!
            t1 = asyncio.create_task(pipe.run("news"))
            await in_confirm.wait()
            await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)  # +151s; 49s before orig_expires
            out1 = await _await_timer_b(t1)
            assert out1.status is JobStatus.FAILED
            assert out1.detail["reason"] == "work_time_budget_no_retry_before_expiry"
            assert out1.detail["requeued"] == 0

            c_row = state.query(
                "SELECT status, attempts, expires_at_s FROM research_confirmations WHERE work_key=?", (key_b2,)
            )[0]
            w_row = rstore.work_state(key_b2)
            assert c_row["status"] == "unavailable"
            assert c_row["attempts"] == 1
            assert c_row["expires_at_s"] == int(orig_expires.timestamp())
            assert w_row["status"] == "confirmation_unavailable"
            assert json.loads(w_row["details_json"]) == {"reason": "work_time_budget_no_retry_before_expiry"}
            assert rstore.available_budget(clock.now_utc()) == spend_before
            assert ledger.get_thesis(th_b2) is not None
            # Never reclaimable at any timestamp!
            assert rstore.due_confirmations(clock.now_utc()) == []
            assert rstore.claim_confirmation(key_b2, clock.now_utc()) is None
            assert rstore.due_confirmations(orig_expires + timedelta(minutes=5)) == []

            # 2. Before orig_expires (t=+155s < +200s): has_pending_confirmation is True AND second AAPL story is blocked!
            hang_confirm = False
            await clock.advance(4)  # +155s (< +200s)
            assert rstore.has_pending_confirmation("AAPL", clock.now_utc()) is True
            active_stories = (story_follow_1,)
            out_blocked = await pipe.run("news")
            assert out_blocked.status is JobStatus.DONE
            blocked_state = rstore.work_state(pipe._story_key(story_follow_1))
            assert blocked_state["status"] == "no_action"
            assert json.loads(blocked_state["details_json"]) == {"reason": "exit_already_pending"}
            assert state.query(
                "SELECT 1 FROM research_confirmations WHERE work_key=?", (pipe._story_key(story_follow_1),)
            ) == []

            # 3. At and after orig_expires (t=+200s and +205s): block lifts and a new AAPL story schedules confirmation!
            await clock.advance(45)  # +200s == orig_expires
            assert rstore.has_pending_confirmation("AAPL", clock.now_utc()) is False
            await clock.advance(5)  # +205s > orig_expires
            active_stories = (story_follow_2,)
            out_unblocked = await pipe.run("news")
            assert out_unblocked.status is JobStatus.DONE
            new_conf = state.query(
                "SELECT status, attempts FROM research_confirmations WHERE work_key=?",
                (pipe._story_key(story_follow_2),),
            )
            assert len(new_conf) == 1 and new_conf[0]["status"] == "complete"

            # 4. SEC-4 scoped exclusion:
            #    (i) Real attempt-3 Timer B terminal confirmation on MSFT with future expires_at_s -> NO block!
            key_att3 = "news:msft-att3"
            rstore.claim_work(key_att3, "MSFT", clock.now_utc())
            th_m = ledger.record_thesis("MSFT", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=key_att3)
            rstore.schedule_confirmation(
                key_att3, "MSFT", "pos-b", clock.now_utc(), clock.now_utc() + timedelta(minutes=25),
                {"thesis_id": th_m, "inputs": make_confirm_inputs("MSFT", clock.now_utc()),
                 "provider": "openai", "model": "gpt-5.6-luna", "evidence_ids": [], "kind": "news", "story_id": "sm"},
            )
            with state.transaction() as conn:
                conn.execute("UPDATE research_confirmations SET status='checking', attempts=3 WHERE work_key=?", (key_att3,))
            assert rstore.requeue_expired_confirmation(ConfirmationClaim(key_att3, 3, th_m), now=clock.now_utc()) == "exhausted"
            assert rstore.has_pending_confirmation("MSFT", clock.now_utc()) is False

            #    (ii) Non-retryable ProviderUnavailable terminal confirmation on NVDA (attempt 1, future expires_at_s) -> NO block!
            from stock_agent.llm_client import ProviderError, ProviderUnavailable

            key_pu = "news:nvda-pu"
            rstore.claim_work(key_pu, "NVDA", clock.now_utc())
            th_n = ledger.record_thesis("NVDA", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=key_pu)
            rstore.schedule_confirmation(
                key_pu, "NVDA", "pos-c", clock.now_utc() - timedelta(minutes=3),
                clock.now_utc() + timedelta(minutes=25),
                {"thesis_id": th_n, "inputs": make_confirm_inputs("NVDA", clock.now_utc()),
                 "provider": "openai", "model": "gpt-5.6-luna", "evidence_ids": [], "kind": "news", "story_id": "sn"},
            )
            async def fail_pu(*_a, **_kw):
                raise ProviderUnavailable(
                    (ProviderError("openai", "gpt-5.6-luna", "invalid_output", code="schema_invalid"),),
                )

            pipe_pu = ResearchPipeline(
                cfg, ledger, cal,
                SimpleNamespace(
                    evaluate=real_analyst.evaluate,
                    confirm_exit=fail_pu,
                ),
                rstore,
                SimpleNamespace(universe=lambda now: asyncio.sleep(0, result=()),
                                news=lambda syms, now: asyncio.sleep(0, result=()),
                                securities=lambda syms, now, **kw: asyncio.sleep(0, result={})),
                gate, clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            await pipe_pu.run("news")
            pu_conf = state.query("SELECT status, attempts, expires_at_s FROM research_confirmations WHERE work_key=?", (key_pu,))[0]
            assert pu_conf["status"] == "unavailable" and pu_conf["attempts"] == 1
            assert pu_conf["expires_at_s"] > int(clock.now_utc().timestamp())
            assert rstore.has_pending_confirmation("NVDA", clock.now_utc()) is False

        state.close()

    asyncio.run(check())


def test_risk6_sec5b_cas_real_commit_failure_rollback_poisoned_close_and_reentrant_guard(tmp_path, monkeypatch):
    """Item 1 (Risk 1 / Security 1 / Test 1a+1b): Dedicated CAS handle containment, independent BUSY bound,
    thrown-COMMIT exact read-back vs held ambiguous claim, shared open-tx guard, and post-poison real
    scheduler protection stop repair + market_regime DONE on the same still-open ledger."""
    import time
    from tests.exec_helpers import wired_scheduler
    from tests.fakes.world import FakeWorld

    def _arm_cas_authorizer(mp, target_db: Path, shared_conn: sqlite3.Connection, *, deny_rollback: bool):
        real_connect = sqlite3.connect

        def _attach(conn: sqlite3.Connection) -> None:
            touched = False

            def _auth(action, arg1, arg2, dbname, source):
                nonlocal touched
                if action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_INSERT) and arg1 in (
                    "research_work",
                    "research_confirmations",
                ):
                    touched = True
                if touched and action == sqlite3.SQLITE_TRANSACTION:
                    if arg1 == "COMMIT":
                        return sqlite3.SQLITE_DENY
                    if deny_rollback and arg1 == "ROLLBACK":
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(_auth)

        _attach(shared_conn)

        def _patched_connect(database, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            db_str = str(database)
            if (str(target_db) in db_str or target_db.name in db_str) and "mode=ro" not in db_str:
                _attach(conn)
            return conn

        mp.setattr(sqlite3, "connect", _patched_connect)

        def _disarm() -> None:
            mp.setattr(sqlite3, "connect", real_connect)
            try:
                shared_conn.set_authorizer(None)
            except Exception:
                pass

        return real_connect, _disarm

    class _OneStorySources:
        def __init__(self, st):
            self.st = st

        async def universe(self, now):
            return (self.st.symbol,) if self.st is not None else ("AAPL",)

        async def news(self, symbols, now):
            return (self.st,) if self.st is not None else ()

        async def securities(self, symbols, now, **kw):
            return {s: make_security(s, now) for s in symbols}

        async def market(self, now):
            spy = make_security("SPY", now)
            qqq = make_security("QQQ", now)
            spy.metrics["session_return"] = -0.015
            qqq.metrics["session_return"] = -0.020
            return (spy, qqq)

    async def check_post_poison(mp):
        loop = asyncio.get_running_loop()
        cfg = make_settings()
        sched_dir = tmp_path / "sched_containment"
        sched_dir.mkdir()
        world = FakeWorld()
        world.install(mp, data_dir=sched_dir)
        world.clock.set_et(2026, 11, 23, 10, 0)

        # Seed 3 positions on synthetic Alpaca broker:
        # 1. SENT: 10 shares @ $100 -> keeps healthy sentinel stop (must NOT be cancelled or resent)
        # 2. AAA:  12 shares @ $50  -> stop tampered to stale 5 shares (must cancel stale 5-sh stop & place 12-sh GTC stop)
        # 3. BBB:   8 shares @ $40  -> stop cancelled/missing (must place 8-sh GTC stop)
        world.price("SENT", 100.0, spread=0.02)
        world.price("AAA", 50.0, spread=0.02)
        world.price("BBB", 40.0, spread=0.02)
        world.price("SPY", 500.0, spread=0.02)
        world.price("QQQ", 400.0, spread=0.02)
        world.alpaca.seed_position("SENT", 10, 95.0)
        world.alpaca.seed_position("AAA", 12, 48.0)
        world.alpaca.seed_position("BBB", 8, 38.0)

        sched, eng = wired_scheduler(world, sched_dir, mp)
        sched_db = sched_dir / "state.db"
        shared_store = sched.ledger.store
        rstore_s = ResearchStore(shared_store, cfg)
        shared_store.apply_migrations()
        gate_s = ResearchGate(sched.ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        sched_alerts: list[tuple[str, str, str, str | None]] = []
        orig_sched_alert = sched._alert

        async def _capture_sched_alert(sev, title, body, key=None):
            sched_alerts.append((sev, title, body, key))
            await orig_sched_alert(sev, title, body, key=key)

        mp.setattr(sched, "_alert", _capture_sched_alert)

        try:
            await sched.calendar.refresh()
            sched._reconciled = await sched._reconcile_scheduler("boot")
            assert sched._reconciled is True
            sched._last_reconcile_at = world.clock.now_et()
            await sched._resume_execution()
            await eng.ensure_protection()

            sent_stops_init = [o for o in world.alpaca.open_orders("SENT") if o.type == "stop" and o.side == "sell"]
            aaa_stops_init = [o for o in world.alpaca.open_orders("AAA") if o.type == "stop" and o.side == "sell"]
            bbb_stops_init = [o for o in world.alpaca.open_orders("BBB") if o.type == "stop" and o.side == "sell"]
            assert len(sent_stops_init) == 1 and sent_stops_init[0].qty == 10
            assert len(aaa_stops_init) == 1 and aaa_stops_init[0].qty == 12
            assert len(bbb_stops_init) == 1 and bbb_stops_init[0].qty == 8
            sentinel_stop_id = sent_stops_init[0].id

            # Degrade AAA's stop to stale qty=5 and cancel BBB's stop completely so next protection cycle must repair both!
            world.alpaca._cancel(aaa_stops_init[0])
            stale_aaa = world.alpaca.submit({
                "symbol": "AAA", "qty": "5", "side": "sell", "type": "stop",
                "stop_price": str(aaa_stops_init[0].stop_price), "time_in_force": "gtc",
                "client_order_id": f"sa-stop-AAA-{world.clock.now_et():%Y%m%d}-5ea1e0000005",
            })
            stale_aaa_id = stale_aaa["id"]
            world.alpaca._cancel(bbb_stops_init[0])
            assert [o.id for o in world.alpaca.open_orders("SENT")] == [sentinel_stop_id]
            assert [o.qty for o in world.alpaca.open_orders("AAA")] == [5]
            assert world.alpaca.open_orders("BBB") == []

            # Seed prior proven-committed 'proposed' row + baseline market_regime='normal' on shared_store
            shared_store.kv_set("research_market_regime", {"regime": "normal", "as_of": world.clock.now().isoformat()})
            prior_prop = "news:prior-committed-prop"
            rstore_s.claim_work(prior_prop, "NVDA", world.clock.now())
            th_pr = sched.ledger.record_thesis("NVDA", {"p": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=prior_prop)
            cal_sess = sched.calendar.session_on(world.clock.now_et().date())
            rstore_s.record_proposal(
                prior_prop, th_pr,
                ResearchPipeline._intent(
                    prior_prop, "NVDA", "buy", None, (th_pr,), Decimal("120"), ("ev-p",), "news", cal_sess,
                ),
            )

            # Seed a due confirmation AND a story so BOTH real CAS shapes experience simultaneous COMMIT + ROLLBACK denial!
            poison_ckey = "news:poison-conf-both"
            rstore_s.claim_work(poison_ckey, "AAA", world.clock.now())
            aaa_pos_id = sched.ledger.open_position_meta("AAA").position_id
            th_pc2 = sched.ledger.record_thesis("AAA", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=poison_ckey)
            rstore_s.schedule_confirmation(
                poison_ckey, "AAA", aaa_pos_id, world.clock.now() - timedelta(minutes=3),
                world.clock.now() + timedelta(minutes=20),
                {"thesis_id": th_pc2, "inputs": make_confirm_inputs("AAA", world.clock.now()), "provider": "openai", "model": "gpt-5.6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": "spc2"},
            )

            poison_story = make_story("poison-story-both", "MSFT", world.clock.now())
            in_poison = asyncio.Event()
            disarm_poison = lambda: None

            async def hang_confirm_poison(*a, **kw):
                nonlocal disarm_poison
                _, disarm_poison = _arm_cas_authorizer(mp, sched_db, shared_store.conn, deny_rollback=True)
                in_poison.set()
                await asyncio.Event().wait()

            async def hang_story_poison(*a, **kw):
                nonlocal disarm_poison
                _, disarm_poison = _arm_cas_authorizer(mp, sched_db, shared_store.conn, deny_rollback=True)
                in_poison.set()
                await asyncio.Event().wait()

            fclock = FakeLoopClock(loop, world.clock.now_et())
            pipe_s = ResearchPipeline(
                cfg, sched.ledger, sched.calendar,
                SimpleNamespace(evaluate=hang_story_poison, confirm_exit=hang_confirm_poison),
                rstore_s, _OneStorySources(poison_story), gate_s,
                clock=world.clock.now, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
                alerts=SimpleNamespace(alert=lambda sev, t, b, key=None: sched_alerts.append((sev, t, b, key))),
            )
            sched.research = pipe_s

            # 1) Expire CONFIRMATION under real simultaneous COMMIT + ROLLBACK denial!
            t_conf = asyncio.create_task(pipe_s.run("news"))
            await in_poison.wait()
            await fclock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
            out_conf = await _await_timer_b(t_conf)
            disarm_poison()
            assert out_conf.status is JobStatus.FAILED
            assert out_conf.detail["reason"] == "work_time_budget_cas_error"
            assert out_conf.detail["requeued"] == 0
            assert shared_store._conn is not None
            assert [i.dedupe_key for i in out_conf.intents] == [prior_prop]

            # 2) Expire STORY through real scheduler live_news runner under simultaneous COMMIT + ROLLBACK denial!
            in_poison.clear()
            ln_wkey = f"{world.clock.now_et().date().isoformat()}:{int(world.clock.now_et().timestamp()) // sched_mod.NEWS_SECONDS}"
            assert sched._schedule_job("live_news", ln_wkey, sched._run_news_slot, timeout=305) is True
            await in_poison.wait()
            await fclock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
            await sched._job_tasks["live_news"]
            await sched._collect_finished_jobs()
            disarm_poison()

            # Test 1a: Shared StateStore is STILL OPEN and plain kv_set succeeds!
            assert shared_store._conn is not None
            assert shared_store.conn.in_transaction is False
            shared_store.kv_set("plain_kv_after_poison", {"ok": True})
            assert shared_store.kv_get("plain_kv_after_poison") == {"ok": True}

            # Independent SQLite read-back proves BOTH rows stayed in 'checking' / 'started' (zero dirty writes on disk!)
            poison_skey = pipe_s._story_key(poison_story)
            with sqlite3.connect(sched_db) as ind_conn:
                cf_row = ind_conn.execute(
                    "SELECT status, attempts FROM research_confirmations WHERE work_key=?", (poison_ckey,)
                ).fetchone()
                st_row = ind_conn.execute(
                    "SELECT status, attempts FROM research_work WHERE work_key=?", (poison_skey,)
                ).fetchone()
                ln_row = ind_conn.execute(
                    "SELECT status FROM job_runs WHERE job='live_news' AND window_key=?", (ln_wkey,)
                ).fetchone()
            assert tuple(cf_row) == ("checking", 1)
            assert tuple(st_row) == ("started", 1)
            assert tuple(ln_row) == (JobStatus.FAILED.value,)
            assert rstore_s.claim_work(poison_skey, "MSFT", world.clock.now()) is None
            assert rstore_s.due_confirmations(world.clock.now() + timedelta(minutes=10)) == []

            # 3) Next REAL scheduler execution cycle through _drive_order_lane -> monitor_tick / ensure_protection
            #    on the SAME still-open ledger (zero restart/reopen)!
            orders_before = len(world.orders_sent())
            cancels_before = len(world.cancels_sent())
            world.clock.advance(seconds=35)
            await sched._drive_order_lane(world.clock.now_et())
            assert sched._order_task is not None
            await sched._order_task
            await sched._drive_order_lane(world.clock.now_et())

            new_orders = world.orders_sent()[orders_before:]
            new_cancels = world.cancels_sent()[cancels_before:]
            sent_after = [o for o in world.alpaca.open_orders("SENT") if o.type == "stop" and o.side == "sell"]
            assert [o.id for o in sent_after] == [sentinel_stop_id]
            assert sent_after[0].qty == 10
            assert all(f"/v2/orders/{sentinel_stop_id}" not in r.path for r in new_cancels)
            assert all(r.json.get("symbol") != "SENT" for r in new_orders if isinstance(r.json, dict))

            aaa_after = [o for o in world.alpaca.open_orders("AAA") if o.type == "stop" and o.side == "sell"]
            bbb_after = [o for o in world.alpaca.open_orders("BBB") if o.type == "stop" and o.side == "sell"]
            assert len(aaa_after) == 1 and aaa_after[0].qty == 12 and aaa_after[0].time_in_force == "gtc"
            assert aaa_after[0].id != stale_aaa_id
            assert len(bbb_after) == 1 and bbb_after[0].qty == 8 and bbb_after[0].time_in_force == "gtc"
            assert [r.path for r in new_cancels] == [f"/v2/orders/{stale_aaa_id}"]
            assert sorted(r.json["symbol"] for r in new_orders) == ["AAA", "BBB"]

            # 4) Subsequent unrelated market_regime job completes through the REAL scheduler runner with DONE read
            #    independently from disk on the SAME still-open ledger (no restart/reopen)!
            mr_wkey = f"{world.clock.now_et().date().isoformat()}:mr-post-poison"
            assert sched._schedule_job("market_regime", mr_wkey, sched._check_for_market_event, timeout=90) is True
            await sched._job_tasks["market_regime"]
            await sched._collect_finished_jobs()
            with sqlite3.connect(sched_db) as ind_conn2:
                mr_row = ind_conn2.execute(
                    "SELECT status, attempts FROM job_runs WHERE job='market_regime' AND window_key=?",
                    (mr_wkey,),
                ).fetchone()
                mr_kv = json.loads(
                    ind_conn2.execute("SELECT value_json FROM kv WHERE key='research_market_regime'").fetchone()[0]
                )
            assert tuple(mr_row) == (JobStatus.DONE.value, 1)
            assert mr_kv["regime"] == "cautious"
            world.assert_no_unexpected_hosts()
        finally:
            sched._shutdown = True
            shared_store.close()

    async def check_commit_ambiguity_and_symlink():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 13, 0, tzinfo=ET))
        cfg = make_settings()

        journal_a = Journal(tmp_path / "journal_a", clock=clock.now_utc)
        db_a = tmp_path / "state_a.db"
        state_a = StateStore(db_a, journal_a, clock=clock.now_utc)
        rstore_a = ResearchStore(state_a, cfg)
        state_a.open()
        ledger_a = make_ledger(state_a, journal_a, clock)
        cal = OfflineCalendar(clock.now_et, open_market=True)
        gate_a = ResearchGate(ledger_a, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        alerts_a: list[tuple[str, str, str, str | None]] = []
        sink_a = SimpleNamespace(alert=lambda sev, title, body, key=None: alerts_a.append((sev, title, body, key)))

        story_a = make_story("commit-deny-ok-rb", "AAPL", clock.now_utc())
        in_eval_a = asyncio.Event()
        disarm_a = lambda: None

        async def hang_eval_a(*args, **kwargs):
            nonlocal disarm_a
            _, disarm_a = _arm_cas_authorizer(monkeypatch, db_a, state_a.conn, deny_rollback=False)
            in_eval_a.set()
            await asyncio.Event().wait()

        pipe_a = ResearchPipeline(
            cfg, ledger_a, cal, SimpleNamespace(evaluate=hang_eval_a), rstore_a, _OneStorySources(story_a), gate_a,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            alerts=sink_a,
        )
        t_a = asyncio.create_task(pipe_a.run("news"))
        await in_eval_a.wait()
        await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
        out_a = await _await_timer_b(t_a)
        disarm_a()

        assert state_a.conn.in_transaction is False
        assert out_a.status is JobStatus.FAILED
        assert out_a.detail["reason"] == "work_time_budget_cas_error"
        assert out_a.detail["requeued"] == 0
        story_a_key = pipe_a._story_key(story_a)
        assert rstore_a.work_state(story_a_key)["status"] == "started"
        with sqlite3.connect(db_a) as ext_conn:
            disk_status = ext_conn.execute(
                "SELECT status FROM research_work WHERE work_key=?", (story_a_key,)
            ).fetchone()[0]
        assert disk_status == "started"
        assert rstore_a.claim_work(story_a_key, "AAPL", clock.now_utc()) is None
        assert "not authorized" not in json.dumps(out_a.detail)
        assert "not authorized" not in json.dumps(list(journal_a.read()))
        assert len(alerts_a) == 1
        assert "not authorized" not in alerts_a[0][2]
        assert str(db_a) not in alerts_a[0][2]
        assert alerts_a[0][3] == "news-expiry:work_time_budget_cas_error"
        state_a.kv_set("health_after_rb", "ok")
        assert state_a.kv_get("health_after_rb") == "ok"

        # Symlink DB path must be declined cleanly without opening a writer!
        sym_claim = rstore_a.claim_work("news:symlink-check", "AAPL", clock.now_utc())
        assert sym_claim is not None
        sym_link = tmp_path / "symlink_state.db"
        sym_link.symlink_to(db_a)
        orig_path = state_a.path
        state_a.path = sym_link
        try:
            assert rstore_a.requeue_expired_work(
                sym_claim, now=clock.now_utc(), story_payload=story_a.payload(), option_idea_id="sym-1",
            ) == "unresolved"
        finally:
            state_a.path = orig_path

        # Thrown COMMIT with in_transaction == False where COMMIT ACTUALLY LANDED on disk (both story + confirmation)
        postcommit_story = make_story("postcommit-ok-story", "NVDA", clock.now_utc())
        pc_skey = pipe_a._story_key(postcommit_story)
        pc_sclaim = rstore_a.claim_work(pc_skey, "NVDA", clock.now_utc())
        assert pc_sclaim is not None
        pc_ckey = "news:postcommit-ok-conf"
        rstore_a.claim_work(pc_ckey, "NVDA", clock.now_utc())
        th_pc = ledger_a.record_thesis("NVDA", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=pc_ckey)
        rstore_a.schedule_confirmation(
            pc_ckey, "NVDA", "pos-nv", clock.now_utc() - timedelta(minutes=3),
            clock.now_utc() + timedelta(minutes=20),
            {"thesis_id": th_pc, "inputs": {}, "provider": "openai", "model": "gpt-5.6-luna",
             "evidence_ids": [], "kind": "news", "story_id": "spc"},
        )
        assert rstore_a.claim_confirmation(pc_ckey, clock.now_utc()) is not None

        real_sqlite_connect = sqlite3.connect

        class _ThrowAfterRealCommitConn:
            def __init__(self, inner: sqlite3.Connection):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            @property
            def in_transaction(self):
                return self._inner.in_transaction

            @property
            def row_factory(self):
                return self._inner.row_factory

            @row_factory.setter
            def row_factory(self, val):
                self._inner.row_factory = val

            def execute(self, sql, *params):
                res = self._inner.execute(sql, *params)
                if sql.strip().upper() == "COMMIT":
                    assert self._inner.in_transaction is False
                    raise sqlite3.OperationalError("simulated post-commit transport glitch")
                return res

        monkeypatch.setattr(
            sqlite3,
            "connect",
            lambda database, *a, **kw: (
                _ThrowAfterRealCommitConn(real_sqlite_connect(database, *a, **kw))
                if "mode=rw" in str(database)
                else real_sqlite_connect(database, *a, **kw)
            ),
        )
        try:
            assert rstore_a.requeue_expired_work(
                pc_sclaim, now=clock.now_utc(), story_payload=postcommit_story.payload(), option_idea_id="pc-id",
            ) == "requeued"
            assert rstore_a.requeue_expired_confirmation(
                ConfirmationClaim(pc_ckey, 1, th_pc), now=clock.now_utc(),
            ) == "requeued"
        finally:
            monkeypatch.setattr(sqlite3, "connect", real_sqlite_connect)
        assert pc_skey not in getattr(rstore_a, "_ambiguous_claims", set())
        assert pc_ckey not in getattr(rstore_a, "_ambiguous_claims", set())
        state_a.close()

    with monkeypatch.context() as mp_ctx:
        asyncio.run(check_post_poison(mp_ctx))
    asyncio.run(check_commit_ambiguity_and_symlink())


def test_block1b_shared_open_tx_and_independent_writer_busy_containment(tmp_path):
    """Item 1b + Shared Open-TX Guard (Risk 1 / Security 1 / Test 1b): Independent external writer holding
    BEGIN IMMEDIATE returns short-bounded 'unresolved' (<0.5s, never blocking event loop or returning 'requeued'),
    and shared handle in open transaction declines immediately with zero CAS and zero dirty _recover enqueue."""
    import time
    from dataclasses import asdict

    class _OneStorySources:
        def __init__(self, st):
            self.st = st

        async def universe(self, now):
            return (self.st.symbol,)

        async def news(self, symbols, now):
            return (self.st,)

        async def securities(self, symbols, now, **kw):
            return {self.st.symbol: make_security(self.st.symbol, now)}

    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 13, 30, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        db_file = tmp_path / "state.db"
        state = StateStore(db_file, journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        ledger = make_ledger(state, journal, clock)
        cal = OfflineCalendar(clock.now_et, open_market=True)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)

        try:
            # 1) Independent external writer holding BEGIN IMMEDIATE -> short-bounded 'unresolved' (<0.5s)!
            busy_story = make_story("ext-writer-busy", "AMZN", clock.now_utc())
            pipe_ref = ResearchPipeline(
                cfg, ledger, cal, SimpleNamespace(), rstore, _OneStorySources(busy_story), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            busy_skey = pipe_ref._story_key(busy_story)
            busy_sclaim = rstore.claim_work(busy_skey, "AMZN", clock.now_utc())
            assert busy_sclaim is not None
            busy_ckey = "news:ext-writer-busy-conf"
            rstore.claim_work(busy_ckey, "AMZN", clock.now_utc())
            th_bz = ledger.record_thesis("AMZN", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=busy_ckey)
            rstore.schedule_confirmation(
                busy_ckey, "AMZN", "pos-amz", clock.now_utc() - timedelta(minutes=3),
                clock.now_utc() + timedelta(minutes=20),
                {"thesis_id": th_bz, "inputs": {}, "provider": "openai", "model": "gpt-5.6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": "sbz"},
            )
            assert rstore.claim_confirmation(busy_ckey, clock.now_utc()) is not None

            ext_writer = sqlite3.connect(db_file, isolation_level=None, timeout=1.0)
            try:
                ext_writer.execute("BEGIN IMMEDIATE")
                ext_writer.execute(
                    "INSERT OR REPLACE INTO kv(key, value_json, updated_at) VALUES ('ext_lock', '1', '2026-11-27T18:30:00Z')"
                )
                t0 = time.perf_counter()
                res_w = rstore.requeue_expired_work(
                    busy_sclaim, now=clock.now_utc(), story_payload=busy_story.payload(), option_idea_id="bz-1",
                )
                dt_w = time.perf_counter() - t0
                t1 = time.perf_counter()
                res_c = rstore.requeue_expired_confirmation(
                    ConfirmationClaim(busy_ckey, 1, th_bz), now=clock.now_utc(),
                )
                dt_c = time.perf_counter() - t1
                assert res_w == "unresolved"
                assert res_c == "unresolved"
                assert dt_w < 0.5, f"requeue_expired_work blocked event loop for {dt_w:.3f}s"
                assert dt_c < 0.5, f"requeue_expired_confirmation blocked event loop for {dt_c:.3f}s"
            finally:
                ext_writer.execute("ROLLBACK")
                ext_writer.close()
            assert rstore.work_state(busy_skey)["status"] == "started"
            assert state.query("SELECT status FROM research_confirmations WHERE work_key=?", (busy_ckey,))[0]["status"] == "checking"

            # 2) Shared handle already in open transaction -> decline immediately, caller tx intact, zero dirty _recover!
            re_story = make_story("reentrant-tx", "MSFT", clock.now_utc())
            re_key = pipe_ref._story_key(re_story)
            re_claim = rstore.claim_work(re_key, "MSFT", clock.now_utc())
            assert re_claim is not None
            re_conf_key = "news:reentrant-conf"
            rstore.claim_work(re_conf_key, "MSFT", clock.now_utc())
            th_re = ledger.record_thesis("MSFT", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=re_conf_key)
            rstore.schedule_confirmation(
                re_conf_key, "MSFT", "pos-m", clock.now_utc() - timedelta(minutes=3),
                clock.now_utc() + timedelta(minutes=20),
                {"thesis_id": th_re, "inputs": {}, "provider": "openai", "model": "gpt-5.6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": "sre"},
            )
            rstore.claim_confirmation(re_conf_key, clock.now_utc())

            live_tx_story = make_story("shared-tx-live", "GOOG", clock.now_utc())
            in_live_tx = asyncio.Event()
            tx_entered = asyncio.Event()
            release_tx = asyncio.Event()

            async def hold_shared_tx_task():
                with state.transaction() as outer_conn:
                    state.kv_set("outer_tx", "1")
                    dirty_key = "news:dirty-uncommitted-proposal"
                    dirty_intent = ResearchPipeline._intent(
                        dirty_key, "GOOG", "buy", None, (th_re,), Decimal("150"), ("ev-d",), "news", cal.session,
                    )
                    outer_conn.execute(
                        "INSERT INTO research_work(work_key, symbol, claimed_at, status, thesis_id, details_json, attempts) "
                        "VALUES (?, 'GOOG', ?, 'proposed', ?, ?, 1)",
                        (dirty_key, clock.now_utc().isoformat(), th_re, json.dumps({"intent": asdict(dirty_intent)}, default=str)),
                    )
                    assert rstore.requeue_expired_work(
                        re_claim, now=clock.now_utc(), story_payload=re_story.payload(), option_idea_id=re_story.story_id,
                    ) == "unresolved"
                    assert rstore.requeue_expired_confirmation(
                        ConfirmationClaim(re_conf_key, 1, th_re), now=clock.now_utc(),
                    ) == "unresolved"
                    assert outer_conn.in_transaction is True
                    tx_entered.set()
                    await release_tx.wait()
                    assert outer_conn.in_transaction is True

            async def hang_when_shared_tx(*a, **kw):
                in_live_tx.set()
                await asyncio.Event().wait()

            pipe_tx = ResearchPipeline(
                cfg, ledger, cal, SimpleNamespace(evaluate=hang_when_shared_tx), rstore,
                _OneStorySources(live_tx_story), gate,
                clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            )
            t_live_tx = asyncio.create_task(pipe_tx.run("news"))
            await in_live_tx.wait()
            holder = asyncio.create_task(hold_shared_tx_task())
            await tx_entered.wait()
            await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
            out_tx = await _await_timer_b(t_live_tx)
            release_tx.set()
            await holder

            assert out_tx.status is JobStatus.FAILED
            assert out_tx.detail["reason"] == "work_time_budget_unresolved"
            assert out_tx.detail["requeued"] == 0
            assert out_tx.intents == ()
            assert out_tx.option_candidates == ()
            assert state.kv_get("outer_tx") == "1"
            assert rstore.work_state(re_key)["status"] == "started"
            assert state.query("SELECT status FROM research_confirmations WHERE work_key=?", (re_conf_key,))[0]["status"] == "checking"
        finally:
            state.close()

    asyncio.run(check())


def test_risk7_sec5d_deferral_bound_on_first_idle_tick_and_persistence_fault_retry(tmp_path, monkeypatch):
    """Item 2 (Risk 2 / Security 2 / Test 2): Standalone atomic upsert to FAILED/deferral_bound_exceeded with
    zero 'started' half-record under real SQLite UPDATE and COMMIT denials, non-joining open caller tx,
    independent read-back on COMMIT ambiguity, and exact single transition/alert/launch on healthy retry."""

    def _arm_bound_authorizer(mp, target_db: Path, shared_conn: sqlite3.Connection, *, mode: str):
        real_connect = sqlite3.connect

        def _attach(conn: sqlite3.Connection) -> None:
            touched_job_runs = False

            def _auth(action, arg1, arg2, dbname, source):
                nonlocal touched_job_runs
                if mode == "deny_update_job_runs":
                    if action == sqlite3.SQLITE_UPDATE and arg1 == "job_runs":
                        return sqlite3.SQLITE_DENY
                elif mode == "deny_commit_job_runs":
                    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) and arg1 == "job_runs":
                        touched_job_runs = True
                    if touched_job_runs and action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT":
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(_auth)

        _attach(shared_conn)

        def _patched_connect(database, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            db_str = str(database)
            if (str(target_db) in db_str or target_db.name in db_str) and "mode=ro" not in db_str:
                _attach(conn)
            return conn

        mp.setattr(sqlite3, "connect", _patched_connect)

        def _disarm() -> None:
            mp.setattr(sqlite3, "connect", real_connect)
            try:
                shared_conn.set_authorizer(None)
            except Exception:
                pass

        return real_connect, _disarm

    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = True
        news_runs: list[datetime] = []
        regime_runs: list[datetime] = []

        stub_research = SimpleNamespace(
            analysis_busy=lambda: busy,
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            run=lambda kind, *a, **kw: asyncio.sleep(0, result=news_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)),
        )
        sched, _, alerts_log = build_offline_scheduler(tmp_path, monkeypatch, clock, research=stub_research)
        db_file = sched.ledger.store.path
        protection_ticks = 0
        sched._engine_resumed = True
        sched._last_reconcile_at = clock.now_et
        sched.engine.normalised = True

        async def _track_protection():
            nonlocal protection_ticks
            protection_ticks += 1

        monkeypatch.setattr(sched.engine, "monitor_tick", _track_protection)
        monkeypatch.setattr(sched, "_drive_order_lane", sched_mod.StockAgentScheduler._drive_order_lane.__get__(sched))

        async def _track_regime():
            regime_runs.append(clock.now_et)
            return JobOutcome(JobStatus.DONE)

        monkeypatch.setattr(sched, "_check_for_market_event", _track_regime)
        monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
        monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)

        try:
            # --- Part (a): First-idle-at-1500s + market_regime cadence + admission-only last-news stamp + no missed-slot replay ---
            first_ep_window = f"{clock.now_et.date().isoformat()}:{int(clock.now_et.timestamp()) // sched_mod.NEWS_SECONDS}"
            await sched._tick(clock.now_et)  # t=0: episode starts, deferred_s=0; last_news NOT stamped on deferral!
            if "market_regime" in sched._job_tasks:
                await sched._job_tasks["market_regime"]
                await sched._collect_finished_jobs()
            assert getattr(sched, "_last_news_time", None) is None
            await clock.advance(1470)  # t=1470s (<1500s): still busy, NOT yet latched, market_regime continues on cadence!
            await sched._tick(clock.now_et)
            if "market_regime" in sched._job_tasks:
                await sched._job_tasks["market_regime"]
                await sched._collect_finished_jobs()
            assert len(regime_runs) >= 2
            assert sched.ledger.job_status("live_news_deferral", first_ep_window) is None
            assert getattr(sched, "_last_news_time", None) is None

            # At t=1500s, analysis lock is NOW IDLE on the very tick >=1500s is reached!
            await clock.advance(30)  # t=1500s
            busy = False
            await sched._tick(clock.now_et)
            if "live_news" in sched._job_tasks:
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

            with sqlite3.connect(db_file) as ind_conn:
                ep1_rows = ind_conn.execute(
                    "SELECT status, attempts, detail_json FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                    (first_ep_window,),
                ).fetchall()
            assert len(ep1_rows) == 1
            assert ep1_rows[0][0] == JobStatus.FAILED.value
            assert ep1_rows[0][1] == 1
            assert json.loads(ep1_rows[0][2]) == {"reason": "deferral_bound_exceeded", "deferred_s": 1500.0}
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{first_ep_window}"]) == 1
            assert len(news_runs) == 1
            assert sched._news_deferral is None
            # Next +30s tick does NOT replay missed 3-min slots!
            await clock.advance(30)
            await sched._tick(clock.now_et)
            assert len(news_runs) == 1

            # --- Part (b): Real SQLite UPDATE denial (Test 2: NO 'started' half-record!) AND real SQLite COMMIT denial
            #               (Risk 2: NO completed evidence, NO launch), open caller tx non-join, then healthy single retry! ---
            busy = True
            await clock.advance(180)
            await sched._tick(clock.now_et)  # Start episode 2
            ep2_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy = False
            # Keep regime idle during fault window so job_runs fault targets live_news_deferral cleanly
            monkeypatch.setattr(sched, "_should_check_regime", lambda: False)

            # 1) Real SQLite UPDATE denial on job_runs (exposes 2-tx 'started' half-record at 954d300!)
            alerts_log.clear()
            prot_before = protection_ticks
            real_conn_fn, disarm_upd = _arm_bound_authorizer(
                monkeypatch, db_file, sched.ledger.store.conn, mode="deny_update_job_runs",
            )
            try:
                await sched._tick(clock.now_et)
                if sched._order_task is not None:
                    await sched._order_task
                with real_conn_fn(db_file) as ind_reader:
                    half_rows = ind_reader.execute(
                        "SELECT status, attempts FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                        (ep2_window,),
                    ).fetchall()
                # MUST be ZERO rows — NO 'started' half-record!
                assert half_rows == []
                assert sched._news_deferral is not None and sched._news_deferral.bound_latched is False
                assert len(news_runs) == 1
                assert [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep2_window}"] == []
                exc_alerts = [a for a in alerts_log if a[3] == "exception:live_news_deferral"]
                assert len(exc_alerts) == 1 and exc_alerts[0][2] == "DatabaseError"
                assert "not authorized" not in json.dumps(alerts_log)
                assert str(db_file) not in json.dumps(alerts_log)
                assert protection_ticks > prot_before
            finally:
                disarm_upd()

            # 2) Real SQLite COMMIT denial on the actual bound write (Risk 2 verbatim requirement!)
            await clock.advance(30)  # deferred_s = 1530.0
            alerts_log.clear()
            prot_before = protection_ticks
            real_conn_fn2, disarm_cmt = _arm_bound_authorizer(
                monkeypatch, db_file, sched.ledger.store.conn, mode="deny_commit_job_runs",
            )
            try:
                await sched._tick(clock.now_et)
                if sched._order_task is not None:
                    await sched._order_task
                with real_conn_fn2(db_file) as ind_reader2:
                    cmt_rows = ind_reader2.execute(
                        "SELECT status, attempts FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                        (ep2_window,),
                    ).fetchall()
                assert cmt_rows == []
                assert sched._news_deferral is not None and sched._news_deferral.bound_latched is False
                assert len(news_runs) == 1
                assert [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep2_window}"] == []
                assert protection_ticks > prot_before
            finally:
                disarm_cmt()

            # 3) Shared handle in an open caller transaction -> must NOT join caller tx!
            with sched.ledger.store.transaction() as caller_tx:
                sched.ledger.store.kv_set("caller_bound_guard", "intact")
                ok_in_tx = await sched._maybe_record_news_deferral_bound(1545.0)
                assert ok_in_tx is False
                assert caller_tx.in_transaction is True
                assert sched._news_deferral.bound_latched is False
            assert sched.ledger.store.kv_get("caller_bound_guard") == "intact"
            with sqlite3.connect(db_file) as ind_reader3:
                assert ind_reader3.execute(
                    "SELECT status FROM job_runs WHERE job='live_news_deferral' AND window_key=?", (ep2_window,)
                ).fetchall() == []

            # 4) Healthy retry on next tick (+30s, deferred_s=1560.0) -> exactly ONE durable FAILED, ONE alert, ONE launch,
            #    and functioning protection!
            await clock.advance(30)
            alerts_log.clear()
            prot_before = protection_ticks
            await sched._tick(clock.now_et)
            if sched._order_task is not None:
                await sched._order_task
            if "live_news" in sched._job_tasks:
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

            with sqlite3.connect(db_file) as ind_reader4:
                final_rows = ind_reader4.execute(
                    "SELECT status, attempts, detail_json FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                    (ep2_window,),
                ).fetchall()
            assert len(final_rows) == 1
            assert final_rows[0][0] == JobStatus.FAILED.value
            assert final_rows[0][1] == 1
            assert json.loads(final_rows[0][2]) == {"reason": "deferral_bound_exceeded", "deferred_s": 1560.0}
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep2_window}"]) == 1
            assert len(news_runs) == 2
            assert sched._news_deferral is None
            assert protection_ticks > prot_before

            # 5) Idempotency + COMMIT-ambiguity exact read-back (COMMIT lands on disk then throws -> read-back confirms!)
            record_fn = getattr(rs_mod, "record_news_deferral_bound")
            assert record_fn(sched.ledger.store, ep2_window, now=clock.now_utc(), deferred_s=1590.0) == (True, False)
            real_c = sqlite3.connect

            class _AmbiguousCommitConn:
                def __init__(self, inner: sqlite3.Connection):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                @property
                def in_transaction(self):
                    return self._inner.in_transaction

                @property
                def row_factory(self):
                    return self._inner.row_factory

                @row_factory.setter
                def row_factory(self, val):
                    self._inner.row_factory = val

                def execute(self, sql, *params):
                    res = self._inner.execute(sql, *params)
                    if sql.strip().upper() == "COMMIT":
                        raise sqlite3.OperationalError("post-commit ambiguity")
                    return res

            monkeypatch.setattr(
                sqlite3,
                "connect",
                lambda db, *a, **kw: _AmbiguousCommitConn(real_c(db, *a, **kw)) if "mode=rw" in str(db) else real_c(db, *a, **kw),
            )
            try:
                assert record_fn(sched.ledger.store, "2026-11-27:ambig-win", now=clock.now_utc(), deferred_s=1505.0) == (True, True)
            finally:
                monkeypatch.setattr(sqlite3, "connect", real_c)
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_block3_news_shutdown_at_entry_wait_race_and_midrun_raises_cancelled_error(tmp_path):
    """Item 3 (Risk 3 / Security 3 / Test 3): Shutdown True at news entry, immediately on lock acquire after
    waiting, or mid-run raises CancelledError with zero work/snapshot/claims/enqueue, balanced lock & counter,
    started_shutting_down removed, and prior durable proposals recoverable on a future eligible run."""

    async def check():
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 11, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(tmp_path / "journal", clock=clock.now_utc)
        state = StateStore(tmp_path / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        cal = OfflineCalendar(clock.now_et, open_market=True)
        snap_calls = 0

        ledger = make_ledger(state, journal, clock)
        orig_snapshot = ledger.snapshot

        def _counted_snapshot():
            nonlocal snap_calls
            snap_calls += 1
            return orig_snapshot()

        ledger.snapshot = _counted_snapshot
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)

        # Seed a prior durable 'proposed' row that MUST stay untouched during cancelled runs and recover later!
        prior_key = "news:prior-durable-proposal"
        rstore.claim_work(prior_key, "NVDA", clock.now_utc())
        th_prior = ledger.record_thesis("NVDA", {"p": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=prior_key)
        rstore.record_proposal(
            prior_key, th_prior,
            ResearchPipeline._intent(
                prior_key, "NVDA", "buy", None, (th_prior,), Decimal("110"), ("ev-pr",), "news", cal.session,
            ),
        )

        st1 = make_story("sd-story-1", "AAPL", clock.now_utc())
        st2 = make_story("sd-story-2", "MSFT", clock.now_utc())
        provider_calls: list[str] = []
        eval_calls: list[str] = []
        shutting_down = True

        class _TrackingSources:
            async def universe(self, now):
                provider_calls.append("universe")
                return ("AAPL", "MSFT")

            async def news(self, symbols, now):
                provider_calls.append("news")
                return (st1, st2)

            async def securities(self, symbols, now, **kw):
                provider_calls.append("securities")
                return {s: make_security(s, now) for s in symbols}

        real_analyst = Analyst(
            LLMClient(
                cfg,
                client=httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda req: httpx.Response(
                            200,
                            json=openai_response_json(
                                "gpt-6-luna",
                                draft_payload("AAPL", st1.evidence.evidence_id, direction="HOLD", conviction=3),
                            ),
                        )
                    )
                ),
                spend=rstore,
                now=clock.now_utc,
            )
        )

        async def _eval_fn(*args, **kwargs):
            nonlocal shutting_down
            eval_calls.append("evaluate")
            res = await real_analyst.evaluate(*args, **kwargs)
            # On mid-run test, flip shutting_down True right after story 1 evaluate returns!
            if flip_midrun:
                shutting_down = True
            return res

        flip_midrun = False
        pipe = ResearchPipeline(
            cfg, ledger, cal, SimpleNamespace(evaluate=_eval_fn), rstore, _TrackingSources(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            shutting_down=lambda: shutting_down,
        )

        try:
            # --- 3.A: Pre-set shutdown=True at entry -> CancelledError before lock/snapshot/sources/claims/recover ---
            snap_calls = 0
            with pytest.raises(asyncio.CancelledError):
                await pipe.run("news")
            assert snap_calls == 0
            assert provider_calls == []
            assert eval_calls == []
            assert pipe._analysis_waiters_or_holders == 0
            assert pipe._analysis_lock.locked() is False
            assert pipe.analysis_busy() is False
            assert rstore.work_state(pipe._story_key(st1)) is None
            assert rstore.work_state(prior_key)["status"] == "proposed"

            # --- 3.B: Wait-race (shutdown=False at entry while waiting on lock, flips True before lock release) ---
            shutting_down = False
            holder_acquired = asyncio.Event()
            release_holder = asyncio.Event()

            async def _lock_holder():
                async with pipe._hold_analysis_lock():
                    holder_acquired.set()
                    await release_holder.wait()

            t_holder = asyncio.create_task(_lock_holder())
            await holder_acquired.wait()

            t_waiter = asyncio.create_task(pipe.run("news"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert pipe._analysis_waiters_or_holders == 2
            # Flip shutdown True BEFORE releasing the analysis lock!
            shutting_down = True
            release_holder.set()
            await t_holder
            with pytest.raises(asyncio.CancelledError):
                await t_waiter

            assert snap_calls == 0
            assert provider_calls == []
            assert eval_calls == []
            assert pipe._analysis_waiters_or_holders == 0
            assert pipe._analysis_lock.locked() is False
            assert pipe.analysis_busy() is False
            assert rstore.work_state(pipe._story_key(st1)) is None
            assert rstore.work_state(prior_key)["status"] == "proposed"

            # --- 3.C: Mid-run shutdown flips True during story 1 -> CancelledError before story 2 is claimed! ---
            shutting_down = False
            flip_midrun = True
            with pytest.raises(asyncio.CancelledError):
                await pipe.run("news")
            assert len(eval_calls) == 1
            assert rstore.work_state(pipe._story_key(st2)) is None
            assert pipe._analysis_waiters_or_holders == 0
            assert pipe._analysis_lock.locked() is False
            assert rstore.work_state(prior_key)["status"] == "proposed"

            # --- 3.D: Future eligible non-shutdown run recovers the prior durable 'proposed' row cleanly! ---
            shutting_down = False
            flip_midrun = False
            provider_calls.clear()
            st_empty = ()
            orig_news = _TrackingSources.news
            _TrackingSources.news = lambda self, syms, now: asyncio.sleep(0, result=st_empty)
            try:
                out_ok = await pipe.run("news")
            finally:
                _TrackingSources.news = orig_news
            assert out_ok.status is JobStatus.DONE
            assert [i.dedupe_key for i in out_ok.intents] == [prior_key]
            assert not hasattr(rp_mod._NewsRunState(), "started_shutting_down")
        finally:
            await real_analyst.close()
            state.close()

    asyncio.run(check())


def test_block4_timer_b_provenance_replacement_tie_and_marker_nondisclosure(tmp_path, caplog):
    """Item 4 (Risk 4 / Security 4 / Test 4): Private Timer B provenance marker rejects fresh replacement
    CancelledError('replacement') from None on BOTH story and confirmation (unresolved, requeued=0), keeps
    ordinary Timer B exact CAS (requeued=1), propagates external/outer/tie/shutdown cancels with zero CAS and
    synchronous sanitized journal/log diagnostic, never leaks marker object, and preserves prior proposals."""
    import logging

    async def run_case(case_dir: Path, *, lane: str, mode: str):
        case_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 14, 0, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(case_dir / "journal", clock=clock.now_utc)
        state = StateStore(case_dir / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        cal = OfflineCalendar(clock.now_et, open_market=True)
        holdings = (
            (
                Holding(
                    "AAPL", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
                    Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-aapl", "AAPL", opened_at=clock.now_utc()),
                ),
            )
            if lane == "confirm"
            else ()
        )
        ledger = make_ledger(state, journal, clock, holdings=holdings)
        gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)
        alerts_seen: list[tuple[str, str, str, str | None]] = []
        sink = SimpleNamespace(alert=lambda sev, t, b, key=None: alerts_seen.append((sev, t, b, key)))

        # Seed prior durable 'proposed' row
        prior_key = "news:prior-b4-prop"
        rstore.claim_work(prior_key, "NVDA", clock.now_utc())
        th_p = ledger.record_thesis("NVDA", {"p": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=prior_key)
        rstore.record_proposal(
            prior_key, th_p,
            ResearchPipeline._intent(
                prior_key, "NVDA", "buy", None, (th_p,), Decimal("130"), ("ev-b4",), "news", cal.session,
            ),
        )

        conf_key = "news:b4-confirm"
        if lane == "confirm":
            rstore.claim_work(conf_key, "AAPL", clock.now_utc())
            th_c = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=conf_key)
            rstore.schedule_confirmation(
                conf_key, "AAPL", "pos-aapl", clock.now_utc() - timedelta(minutes=3),
                clock.now_utc() + timedelta(minutes=20),
                {"thesis_id": th_c, "inputs": make_confirm_inputs("AAPL", clock.now_utc()), "provider": "openai", "model": "gpt-5.6-luna",
                 "evidence_ids": [], "kind": "news", "story_id": "sb4"},
            )

        story_main = make_story("b4-main", "AAPL", clock.now_utc(), materiality=9)
        story_tail = make_story("b4-tail", "ZZZ", clock.now_utc(), materiality=6)
        entered = asyncio.Event()
        sd_flag = False

        async def _provider_wait(*a, **kw):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if mode == "replacement":
                    raise asyncio.CancelledError("replacement") from None
                raise

        analyst = SimpleNamespace(
            evaluate=_provider_wait if lane == "story" else None,
            confirm_exit=_provider_wait if lane == "confirm" else None,
        )

        class _Src:
            async def universe(self, now):
                return ("AAPL", "ZZZ")

            async def news(self, symbols, now):
                return (story_tail,) if lane == "confirm" else (story_main, story_tail)

            async def securities(self, symbols, now, **kw):
                return {s: make_security(s, now) for s in symbols}

        pipe = ResearchPipeline(
            cfg, ledger, cal, analyst, rstore, _Src(), gate,
            clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
            alerts=sink, shutting_down=lambda: sd_flag,
        )
        caplog.clear()
        try:
            if mode == "outer_timeout":
                async def _outer_wrap():
                    async with asyncio.timeout(40):
                        return await pipe.run("news")

                task = asyncio.create_task(_outer_wrap())
            else:
                task = asyncio.create_task(pipe.run("news"))

            await entered.wait()

            if mode in ("replacement", "ordinary_b"):
                await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)
                out = await _await_timer_b(task)
                assert out.status is JobStatus.FAILED
                assert [i.dedupe_key for i in out.intents] == [prior_key]
                assert rstore.work_state(pipe._story_key(story_tail)) is None
                if mode == "replacement":
                    assert out.detail["reason"] == "work_time_budget_unresolved"
                    assert out.detail["requeued"] == 0
                    if lane == "story":
                        st = rstore.work_state(pipe._story_key(story_main))
                        assert st["status"] == "started" and st["attempts"] == 1
                    else:
                        cf = state.query("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (conf_key,))[0]
                        assert cf["status"] == "checking" and cf["attempts"] == 1
                        assert rstore.work_state(conf_key)["status"] == "confirmation_pending"
                else:
                    assert out.detail["reason"] == "work_time_budget_requeued"
                    assert out.detail["requeued"] == 1
                    if lane == "story":
                        st = rstore.work_state(pipe._story_key(story_main))
                        assert st["status"] == "retry" and st["attempts"] == 1
                    else:
                        cf = state.query("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (conf_key,))[0]
                        assert cf["status"] == "waiting" and cf["attempts"] == 1
                assert "<object object at 0x" not in json.dumps(out.detail)
            else:
                if mode == "outer_timeout":
                    with pytest.raises(TimeoutError):
                        await clock.advance(45)
                        await task
                elif mode == "tie":
                    # Fire Timer B's scheduled callback AND external task.cancel(...) on the exact same turn!
                    clock.mono_offset += NEWS_WORK_TIMEOUT_SECONDS + 1
                    for h in list(getattr(loop, "_scheduled", ())):
                        if not h.cancelled() and h._when <= loop.time():
                            h._run()
                            h.cancel()
                    task.cancel("external-caller-msg")
                    with pytest.raises(asyncio.CancelledError) as exc_info:
                        await task
                    # Clean CancelledError() re-raised on tie — private marker NEVER in args!
                    assert exc_info.value.args == ()
                elif mode == "external":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError) as exc_info:
                        await task
                    assert all(type(a) is not object for a in exc_info.value.args)
                elif mode == "shutdown":
                    sd_flag = True
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

                # Zero CAS on real cancel, no awaited alert, synchronous journal + warning log emitted!
                assert alerts_seen == []
                assert rstore.work_state(pipe._story_key(story_tail)) is None
                if lane == "story":
                    st = rstore.work_state(pipe._story_key(story_main))
                    assert st["status"] == "started" and st["attempts"] == 1
                else:
                    cf = state.query("SELECT status, attempts FROM research_confirmations WHERE work_key=?", (conf_key,))[0]
                    assert cf["status"] == "checking" and cf["attempts"] == 1
                j_entries = [
                    e for e in journal.read()
                    if e.get("kind") == "research.news_expiry" and e.get("reason") == "work_time_budget_unresolved"
                ]
                assert len(j_entries) == 1
                assert any("live_news cancelled with active claim" in rec.getMessage() for rec in caplog.records)
                # Next eligible non-shutdown run still recovers prior committed proposal!
                sd_flag = False
                class _IdleSrc:
                    async def universe(self, now):
                        return ("NVDA",)
                    async def news(self, symbols, now):
                        return ()
                    async def securities(self, symbols, now, **kw):
                        return {"NVDA": make_security("NVDA", now)}

                pipe_next = ResearchPipeline(
                    cfg, ledger, cal, SimpleNamespace(), rstore, _IdleSrc(), gate,
                    clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
                )
                # Push confirmation due_at into future so idle recovery run completes immediately
                if lane == "confirm":
                    state.conn.execute("UPDATE research_confirmations SET status='expired' WHERE work_key=?", (conf_key,))
                    state.conn.commit()
                out_next = await pipe_next.run("news")
                assert [i.dedupe_key for i in out_next.intents] == [prior_key]

            assert "<object object at 0x" not in caplog.text
            assert "<object object at 0x" not in json.dumps(list(journal.read()))
            assert "<object object at 0x" not in json.dumps(alerts_seen)
        finally:
            state.close()

    with caplog.at_level(logging.WARNING):
        n = 0
        for lane in ("story", "confirm"):
            for mode in ("replacement", "ordinary_b", "tie", "external", "outer_timeout", "shutdown"):
                n += 1
                asyncio.run(run_case(tmp_path / f"b4_{n}", lane=lane, mode=mode))


# ==============================================================================
# R040 Closed-List Regression Suite (040659d -> news_defer4, Items 1–3)
# ==============================================================================


async def _r040_expiry_case(
    case_dir: Path,
    monkeypatch,
    caplog,
    *,
    lane: str,
    trigger: str,
    journal_fail_once: bool = False,
    via_scheduler: bool = False,
) -> None:
    loop = asyncio.get_running_loop()
    clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 40, tzinfo=ET))
    monkeypatch.setattr(sched_mod, "_now_et", lambda: clock.now_et)
    monkeypatch.setattr(sched_mod, "_now_utc", clock.now_utc)

    cfg = make_settings()
    journal = Journal(case_dir / "journal", clock=clock.now_utc)
    state = StateStore(case_dir / "state.db", journal, clock=clock.now_utc)
    rstore = ResearchStore(state, cfg)
    state.open()
    cal = OfflineCalendar(clock.now_et, open_market=True)
    holdings = (
        (
            Holding(
                "AAPL", Decimal("10"), Decimal("10"), Decimal("100"), Decimal("100"), True,
                Decimal("1000"), Decimal("1000"), meta=PositionMeta("pos-aapl", "AAPL", opened_at=clock.now_utc()),
            ),
        )
        if lane == "confirm"
        else ()
    )
    ledger = make_ledger(state, journal, clock, holdings=holdings)
    gate = ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg)

    prior_key = f"news:prior-{lane}-{trigger}"
    rstore.claim_work(prior_key, "NVDA", clock.now_utc())
    th_p = ledger.record_thesis("NVDA", {"p": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=prior_key)
    rstore.record_proposal(
        prior_key, th_p,
        ResearchPipeline._intent(
            prior_key, "NVDA", "buy", None, (th_p,), Decimal("130"), ("ev-r040",), "news", cal.session,
        ),
    )

    conf_key = f"news:conf-{trigger}"
    if lane == "confirm":
        rstore.claim_work(conf_key, "AAPL", clock.now_utc())
        th_c = ledger.record_thesis("AAPL", {"h": 1}, ThesisRole.HELD_REVIEW, source="openai/gpt", decision_id=conf_key)
        rstore.schedule_confirmation(
            conf_key, "AAPL", "pos-aapl", clock.now_utc() - timedelta(minutes=3),
            clock.now_utc() + timedelta(minutes=20),
            {
                "thesis_id": th_c,
                "inputs": make_confirm_inputs("AAPL", clock.now_utc()),
                "provider": "openai",
                "model": "gpt-5.6-luna",
                "evidence_ids": [],
                "kind": "news",
                "story_id": "sr040",
            },
        )

    story_main = make_story(f"r040-{lane}-{trigger}", "AAPL", clock.now_utc(), materiality=9)
    provider_entered = asyncio.Event()
    alert_entered = asyncio.Event()
    release_alert = asyncio.Event()
    sd_flag = False
    cas_calls = 0

    orig_work_cas = rstore.requeue_expired_work
    orig_conf_cas = rstore.requeue_expired_confirmation

    def _wrap_work_cas(*a, **kw):
        nonlocal cas_calls, sd_flag
        cas_calls += 1
        res = orig_work_cas(*a, **kw)
        if trigger == "own_cas_then_shutdown":
            sd_flag = True
        return res

    def _wrap_conf_cas(*a, **kw):
        nonlocal cas_calls, sd_flag
        cas_calls += 1
        res = orig_conf_cas(*a, **kw)
        if trigger == "own_cas_then_shutdown":
            sd_flag = True
        return res

    monkeypatch.setattr(rstore, "requeue_expired_work", _wrap_work_cas)
    monkeypatch.setattr(rstore, "requeue_expired_confirmation", _wrap_conf_cas)

    if journal_fail_once:
        import errno
        import stock_agent.journal as journal_mod

        real_os_write = journal_mod.os.write
        failed_once = False

        def _enospc_once_write(fd: int, buf: bytes | memoryview) -> int:
            nonlocal failed_once
            raw = bytes(buf)
            if not failed_once and b'"kind":"research.news_expiry"' in raw:
                failed_once = True
                raise OSError(errno.ENOSPC, "enospc")
            return real_os_write(fd, buf)

        monkeypatch.setattr(journal_mod.os, "write", _enospc_once_write)

    async def _provider_wait(*a, **kw):
        provider_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if trigger != "own_cas_then_shutdown":
                raise asyncio.CancelledError("replacement") from None
            raise

    async def _suspended_alert(sev, title, body, key=None):
        if key and key.startswith("news-expiry:"):
            alert_entered.set()
            await release_alert.wait()

    analyst = SimpleNamespace(
        evaluate=_provider_wait if lane == "story" else None,
        confirm_exit=_provider_wait if lane == "confirm" else None,
    )

    class _Src:
        async def universe(self, now):
            return ("AAPL",)

        async def news(self, symbols, now):
            return () if lane == "confirm" else (story_main,)

        async def securities(self, symbols, now, **kw):
            return {s: make_security(s, now) for s in symbols}

    sched = None
    if via_scheduler:
        sched, _, _ = build_offline_scheduler(case_dir / "sched", monkeypatch, clock, research=None)
        sched.ledger = ledger
        sched.research_store = rstore

    pipe = ResearchPipeline(
        cfg, ledger, cal, analyst, rstore, _Src(), gate,
        clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
        alerts=SimpleNamespace(alert=_suspended_alert),
        shutting_down=(lambda: sched._shutdown) if sched is not None else (lambda: sd_flag),
    )
    if sched is not None:
        sched.research = pipe

    caplog.clear()
    try:
        if sched is not None:
            sched._schedule_job("live_news", "2026-11-27:r040", sched._run_news_slot, timeout=600)
            task = sched._job_tasks["live_news"]
        elif trigger == "outer_timeout":
            async def _outer():
                async with asyncio.timeout(NEWS_WORK_TIMEOUT_SECONDS + 20):
                    return await pipe.run("news")

            task = asyncio.create_task(_outer())
        else:
            task = asyncio.create_task(pipe.run("news"))

        await provider_entered.wait()
        await clock.advance(NEWS_WORK_TIMEOUT_SECONDS + 1)

        if trigger == "own_cas_then_shutdown":
            with pytest.raises(asyncio.CancelledError):
                await _await_timer_b(task)
            assert cas_calls == 1
            with sqlite3.connect(case_dir / "state.db") as ind:
                if lane == "story":
                    row = ind.execute(
                        "SELECT status, attempts FROM research_work WHERE work_key=?",
                        (pipe._story_key(story_main),),
                    ).fetchone()
                    assert row == ("retry", 1)
                else:
                    row = ind.execute(
                        "SELECT status, attempts FROM research_confirmations WHERE work_key=?",
                        (conf_key,),
                    ).fetchone()
                    assert row == ("waiting", 1)
                assert ind.execute(
                    "SELECT status FROM research_work WHERE work_key=?", (prior_key,)
                ).fetchone() == ("proposed",)
            expiry_events = [e for e in journal.read() if e.get("kind") == "research.news_expiry"]
            assert expiry_events == []
            assert "work_time_budget_unresolved" not in caplog.text
            return

        for _ in range(10):
            if alert_entered.is_set() or task.done():
                break
            await asyncio.sleep(0)
        if task.done():
            await task
        assert alert_entered.is_set()
        assert cas_calls == 0

        if trigger == "flag_shutdown":
            if sched is not None:
                sched._shutdown = True
            else:
                sd_flag = True
            release_alert.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif trigger == "task_cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif trigger == "outer_timeout":
            with pytest.raises(TimeoutError):
                await clock.advance(25)
                await task

        with sqlite3.connect(case_dir / "state.db") as ind:
            assert ind.execute(
                "SELECT status FROM research_work WHERE work_key=?", (prior_key,)
            ).fetchone() == ("proposed",)
            assert ind.execute("SELECT COUNT(*) FROM order_intents").fetchone()[0] == 0
            if sched is not None:
                jr = ind.execute(
                    "SELECT status FROM job_runs WHERE job='live_news' AND window_key='2026-11-27:r040'"
                ).fetchone()
                assert jr == ("started",)
            if lane == "story":
                assert ind.execute(
                    "SELECT status, attempts FROM research_work WHERE work_key=?",
                    (pipe._story_key(story_main),),
                ).fetchone() == ("started", 1)
            else:
                assert ind.execute(
                    "SELECT status, attempts FROM research_confirmations WHERE work_key=?",
                    (conf_key,),
                ).fetchone() == ("checking", 1)

        funnel_events = [e for e in journal.read() if e.get("kind") == "research.entry_funnel"]
        assert funnel_events == []

        expected_key = pipe._story_key(story_main) if lane == "story" else conf_key
        expiry_events = [e for e in journal.read() if e.get("kind") == "research.news_expiry"]
        assert len(expiry_events) == 1
        assert expiry_events[0]["reason"] == "work_time_budget_unresolved"
        assert expiry_events[0]["work_key"] == expected_key
        warn_lines = [
            r.getMessage() for r in caplog.records
            if "work_time_budget_unresolved" in r.getMessage() and expected_key in r.getMessage()
        ]
        assert len(warn_lines) == 1
    finally:
        if sched is not None:
            sched.ledger.store.close()
        state.close()


@pytest.mark.parametrize("lane,via_scheduler", [("story", True), ("story", False), ("confirm", False)])
def test_r040_item1a_flag_shutdown_during_expiry_warning(tmp_path, monkeypatch, caplog, lane, via_scheduler):
    """Risk Item 1: flag-only shutdown while _warn_expiry_issue is suspended (story + confirmation + scheduler)."""
    import logging

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _r040_expiry_case(
                tmp_path / f"sd_{lane}_{via_scheduler}",
                monkeypatch,
                caplog,
                lane=lane,
                trigger="flag_shutdown",
                via_scheduler=via_scheduler,
            )
        )


@pytest.mark.parametrize("lane,trigger", [("story", "task_cancel"), ("confirm", "outer_timeout")])
def test_r040_item1b_real_cancel_during_expiry_warning_sync_evidence(tmp_path, monkeypatch, caplog, lane, trigger):
    """Risk Item 1: real task/outer cancel during suspended _warn_expiry_issue preserves sync unresolved evidence
    without relying on a fallible initial expiry-warning append and without duplicate writes/reports."""
    import logging

    with caplog.at_level(logging.WARNING):
        # Healthy journal: no duplicate writes when cancel arrives during suspended alert
        asyncio.run(
            _r040_expiry_case(
                tmp_path / f"cancel_ok_{lane}",
                monkeypatch,
                caplog,
                lane=lane,
                trigger=trigger,
                journal_fail_once=False,
            )
        )
        # Fallible initial journal.append raising OSError once: cancel fallback synchronously writes evidence once
        asyncio.run(
            _r040_expiry_case(
                tmp_path / f"cancel_flaky_{lane}",
                monkeypatch,
                caplog,
                lane=lane,
                trigger=trigger,
                journal_fail_once=True,
            )
        )


@pytest.mark.parametrize("lane", ["story", "confirm"])
def test_r040_item1c_own_cas_proven_before_shutdown_not_rolled_back(tmp_path, monkeypatch, caplog, lane):
    """Risk Item 1: if shutdown flips after synchronous own-expiry CAS completion, cancel before recovery/outcome
    without rolling back the proven CAS or emitting bogus unresolved evidence."""
    import logging

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _r040_expiry_case(
                tmp_path / f"own_cas_{lane}",
                monkeypatch,
                caplog,
                lane=lane,
                trigger="own_cas_then_shutdown",
            )
        )


def test_r040_item1d_shutdown_on_last_post_commit_await_cancels_before_tail_recovery(tmp_path, caplog):
    """Risk Item 1: flag-only shutdown during the last story's awaited post-commit notification cancels
    before nominal tail _recover/enqueue, leaving prior committed 'proposed' untouched."""
    import logging

    async def _run(case_dir: Path) -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 45, tzinfo=ET))
        cfg = make_settings()
        journal = Journal(case_dir / "journal", clock=clock.now_utc)
        state = StateStore(case_dir / "state.db", journal, clock=clock.now_utc)
        rstore = ResearchStore(state, cfg)
        state.open()
        cal = OfflineCalendar(clock.now_et, open_market=True)
        ledger = make_ledger(state, journal, clock)
        blocker_gate = ResearchGate(
            ledger, SimpleNamespace(research_entry_blockers=lambda *_: ("quote_stale_or_unavailable",)), cfg,
        )

        prior_key = "news:prior-tail-prop"
        rstore.claim_work(prior_key, "NVDA", clock.now_utc())
        th_p = ledger.record_thesis("NVDA", {"p": 1}, ThesisRole.ENTRY_CANDIDATE, source="openai/gpt", decision_id=prior_key)
        rstore.record_proposal(
            prior_key, th_p,
            ResearchPipeline._intent(
                prior_key, "NVDA", "buy", None, (th_p,), Decimal("130"), ("ev-tail",), "news", cal.session,
            ),
        )

        last_story = make_story("tail-post-commit", "MSFT", clock.now_utc(), materiality=9)
        alert_entered = asyncio.Event()
        release_alert = asyncio.Event()
        sd_flag = False

        async def _post_commit_alert(sev, title, body, key=None):
            if key and key.startswith("research_entry_inputs:"):
                alert_entered.set()
                await release_alert.wait()

        class _OneStorySrc:
            async def universe(self, now):
                return ("MSFT",)

            async def news(self, symbols, now):
                return (last_story,)

            async def securities(self, symbols, now, **kw):
                return {"MSFT": make_security("MSFT", now)}

        async def _fast_ep(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            payload = draft_payload("MSFT", last_story.evidence.evidence_id, direction="BUY", conviction=9)
            return httpx.Response(
                200, json=openai_response_json(body["model"], payload, grounded_url=last_story.evidence.url),
            )

        caplog.clear()
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_fast_ep)) as http:
                analyst = Analyst(LLMClient(cfg, client=http, spend=rstore, now=clock.now_utc))
                pipe = ResearchPipeline(
                    cfg, ledger, cal, analyst, rstore, _OneStorySrc(), blocker_gate,
                    clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
                    alerts=SimpleNamespace(alert=_post_commit_alert),
                    shutting_down=lambda: sd_flag,
                )
                recover_calls = 0
                orig_recover = pipe._recover

                def _spy_recover():
                    nonlocal recover_calls
                    recover_calls += 1
                    return orig_recover()

                pipe._recover = _spy_recover
                task = asyncio.create_task(pipe.run("news"))
                await alert_entered.wait()

                assert rstore.work_state(pipe._story_key(last_story))["status"] == "no_action"
                sd_flag = True
                release_alert.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

                assert recover_calls == 0
                assert rstore.work_state(prior_key)["status"] == "proposed"
                assert [e for e in journal.read() if e.get("kind") == "research.news_expiry"] == []
                assert [e for e in journal.read() if e.get("kind") == "research.entry_funnel"] == []

                sd_flag = False

                class _IdleSrc:
                    async def universe(self, now):
                        return ("NVDA",)

                    async def news(self, symbols, now):
                        return ()

                    async def securities(self, symbols, now, **kw):
                        return {"NVDA": make_security("NVDA", now)}

                pipe_ok = ResearchPipeline(
                    cfg, ledger, cal, analyst, rstore, _IdleSrc(),
                    ResearchGate(ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg),
                    clock=clock.now_utc, focus=lambda **_: (), daily_focus=lambda **_: (), directives=lambda **_: {},
                )
                out_ok = await pipe_ok.run("news")
                assert [i.dedupe_key for i in out_ok.intents] == [prior_key]
        finally:
            state.close()

    with caplog.at_level(logging.WARNING):
        asyncio.run(_run(tmp_path / "tail_post_commit"))


@pytest.mark.parametrize("seed_kind", ["empty_json", "reason_only"])
def test_r040_item2_deferral_bound_null_safe_incomplete_row_atomic_repair(tmp_path, monkeypatch, seed_kind):
    """Risk Item 2 (040659d):
    Real SQLite, zero injected failure:
    - 'empty_json': failed live_news_deferral row with finished_at, eligible_retry_at=NULL, and default '{}'
      (SQL NOT(NULL) trap) is atomically replaced in a standalone commit, latches, alerts once, and launches.
    - 'reason_only': failed row with '{"reason":"deferral_bound_exceeded"}' missing numeric deferred_s (plus
      additional incomplete shapes) is atomically replaced, while a complete row remains a strict no-op.
    """

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        monkeypatch.setattr(sched_mod, "_now_et", lambda: clock.now_et)
        monkeypatch.setattr(sched_mod, "_now_utc", clock.now_utc)

        busy = True
        news_runs: list[datetime] = []
        stub_research = SimpleNamespace(
            analysis_busy=lambda: busy,
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            run=lambda kind, *a, **kw: asyncio.sleep(
                0, result=news_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)
            ),
        )
        sched, _, alerts_log = build_offline_scheduler(tmp_path / seed_kind, monkeypatch, clock, research=stub_research)
        db_file = sched.ledger.store.path
        monkeypatch.setattr(sched, "_should_check_regime", lambda: False)
        monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
        monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)

        try:
            await sched._tick(clock.now_et)
            ep_window = sched._news_deferral.first_window
            stamp = clock.now_utc().isoformat()
            seed_detail = "{}" if seed_kind == "empty_json" else json.dumps({"reason": "deferral_bound_exceeded"})
            with sqlite3.connect(db_file) as seed_conn:
                seed_conn.execute(
                    "INSERT INTO job_runs(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                    "VALUES ('live_news_deferral', ?, 'failed', 1, ?, ?, NULL, ?)",
                    (ep_window, stamp, stamp, seed_detail),
                )
                seed_conn.commit()

            await clock.advance(1500)
            busy = False
            await sched._tick(clock.now_et)
            if "live_news" in sched._job_tasks:
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

            with sqlite3.connect(db_file) as ind:
                row = ind.execute(
                    "SELECT status, attempts, eligible_retry_at, detail_json "
                    "FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                    (ep_window,),
                ).fetchone()
            assert row is not None
            assert row[0] == "failed" and row[1] == 1 and row[2] is None
            assert json.loads(row[3]) == {"reason": "deferral_bound_exceeded", "deferred_s": 1500.0}
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
            assert sched._news_deferral is None

            if seed_kind == "reason_only":
                record_fn = rs_mod.record_news_deferral_bound
                incomplete_rows = [
                    ("w_null_def", "failed", 1, stamp, stamp, None, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": None})),
                    ("w_str_def", "failed", 1, stamp, stamp, None, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": "1500"})),
                    ("w_bool_def", "failed", 1, stamp, stamp, None, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": True})),
                    ("w_neg_def", "failed", 1, stamp, stamp, None, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": -1})),
                    ("w_zero_att", "failed", 0, stamp, stamp, None, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})),
                    ("w_empty_fin", "failed", 1, stamp, "", None, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})),
                    ("w_has_retry", "failed", 1, stamp, stamp, stamp, json.dumps({"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})),
                    ("w_started", "started", 1, stamp, None, None, "{}"),
                ]
                for wkey, st_val, att, s_at, f_at, r_at, djson in incomplete_rows:
                    with sqlite3.connect(db_file) as seed_conn:
                        seed_conn.execute(
                            "INSERT INTO job_runs(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                            "VALUES ('live_news_deferral', ?, ?, ?, ?, ?, ?, ?)",
                            (wkey, st_val, att, s_at, f_at, r_at, djson),
                        )
                        seed_conn.commit()
                    assert record_fn(sched.ledger.store, wkey, now=clock.now_utc(), deferred_s=1512.3) == (True, True)
                    assert record_fn(sched.ledger.store, wkey, now=clock.now_utc(), deferred_s=1999.0) == (True, False)
                    with sqlite3.connect(db_file) as ind:
                        repaired = ind.execute(
                            "SELECT status, attempts, started_at, finished_at, eligible_retry_at, detail_json "
                            "FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                            (wkey,),
                        ).fetchone()
                    assert repaired[0] == "failed" and repaired[1] >= 1
                    assert repaired[2] and repaired[3] and repaired[4] is None
                    assert json.loads(repaired[5]) == {"reason": "deferral_bound_exceeded", "deferred_s": 1512.3}
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_r040_item3a_deferral_after_commit_readback_loss_publishes_once(tmp_path, monkeypatch, caplog):
    """Risk Item 3 (040659d): when real COMMIT lands FAILED/deferral_bound_exceeded on disk but the independent
    reader raises sqlite3.OperationalError, Call 1 stays unlatched with zero bound alert/journal/launch, and
    Call 2 confirms durability and emits the bound journal records + keyed alert exactly once before launch."""
    import logging

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        monkeypatch.setattr(sched_mod, "_now_et", lambda: clock.now_et)
        monkeypatch.setattr(sched_mod, "_now_utc", clock.now_utc)

        busy = True
        news_runs: list[datetime] = []
        stub_research = SimpleNamespace(
            analysis_busy=lambda: busy,
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            run=lambda kind, *a, **kw: asyncio.sleep(
                0, result=news_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)
            ),
        )
        sched, _, alerts_log = build_offline_scheduler(
            tmp_path / "s_rb_a", monkeypatch, clock, research=stub_research
        )
        journal = sched.ledger.journal
        db_file = sched.ledger.store.path
        protection_ticks = 0
        sched._engine_resumed = True
        sched._last_reconcile_at = clock.now_et
        sched.engine.normalised = True

        async def _track_protection():
            nonlocal protection_ticks
            protection_ticks += 1

        monkeypatch.setattr(sched.engine, "monitor_tick", _track_protection)
        monkeypatch.setattr(sched, "_drive_order_lane", sched_mod.StockAgentScheduler._drive_order_lane.__get__(sched))
        monkeypatch.setattr(sched, "_should_check_regime", lambda: False)
        monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
        monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)

        real_connect = sqlite3.connect

        try:
            await sched._tick(clock.now_et)
            if sched._order_task is not None:
                await sched._order_task
            await sched._collect_finished_jobs()
            ep1_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy = False
            alerts_log.clear()
            caplog.clear()
            prot_before = protection_ticks

            def _ro_op_error(target, *a, **kw):
                if kw.get("uri") and "mode=ro" in str(target):
                    raise sqlite3.OperationalError(f"ro verify lock glitch {db_file}")
                return real_connect(target, *a, **kw)

            monkeypatch.setattr(rs_mod.sqlite3, "connect", _ro_op_error)
            await sched._tick(clock.now_et)
            if sched._order_task is not None:
                await sched._order_task
            await sched._collect_finished_jobs()
            monkeypatch.setattr(rs_mod.sqlite3, "connect", real_connect)

            with real_connect(db_file) as ind:
                disk_rows = ind.execute(
                    "SELECT status, attempts, detail_json FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                    (ep1_window,),
                ).fetchall()
            assert len(disk_rows) == 1
            assert disk_rows[0][0] == "failed" and disk_rows[0][1] == 1
            assert json.loads(disk_rows[0][2]) == {"reason": "deferral_bound_exceeded", "deferred_s": 1500.0}

            assert sched._news_deferral is not None
            assert sched._news_deferral.bound_latched is False
            assert len(news_runs) == 0
            assert [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep1_window}"] == []
            assert [
                e for e in journal.read()
                if e.get("kind") == "research.news_deferral"
                and e.get("status") == "bound_exceeded"
                and e.get("window_key") == ep1_window
            ] == []
            assert protection_ticks > prot_before
            assert str(db_file) not in caplog.text
            assert str(db_file) not in json.dumps(alerts_log)
            assert "ro verify lock glitch" not in caplog.text
            assert "ro verify lock glitch" not in json.dumps(alerts_log)

            await clock.advance(30)
            alerts_log.clear()
            await sched._tick(clock.now_et)
            if sched._order_task is not None:
                await sched._order_task
            if "live_news" in sched._job_tasks:
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

            bound_alerts_1 = [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep1_window}"]
            assert len(bound_alerts_1) == 1
            assert "deferred_s=1500.0" in bound_alerts_1[0][2]
            bound_j_1 = [
                e for e in journal.read()
                if e.get("kind") == "research.news_deferral"
                and e.get("status") == "bound_exceeded"
                and e.get("window_key") == ep1_window
            ]
            assert len(bound_j_1) == 1
            assert bound_j_1[0]["deferred_s"] == 1500.0
            dec_j_1 = [
                e for e in journal.read()
                if e.get("kind") == "decision"
                and e.get("job") == "live_news_deferral"
                and e.get("window_key") == ep1_window
            ]
            assert len(dec_j_1) == 1
            assert len(news_runs) == 1
            assert sched._news_deferral is None
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.WARNING):
        asyncio.run(_run())


def test_r040_item3b_deferral_file_and_readback_oserror_normalized(tmp_path, monkeypatch, caplog):
    """Risk Item 3 (040659d): dedicated file/read-back OSError (including Path.resolve OSError and post-commit
    ro read-back OSError) is normalised to the bounded sanitised StateUnavailable fault without escaping raw
    OSError or leaking paths/errno, and multi-tick busy->busy->idle ambiguity recovery publishes once."""
    import errno
    import logging

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        monkeypatch.setattr(sched_mod, "_now_et", lambda: clock.now_et)
        monkeypatch.setattr(sched_mod, "_now_utc", clock.now_utc)

        busy = True
        news_runs: list[datetime] = []
        stub_research = SimpleNamespace(
            analysis_busy=lambda: busy,
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            run=lambda kind, *a, **kw: asyncio.sleep(
                0, result=news_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)
            ),
        )
        sched, _, alerts_log = build_offline_scheduler(
            tmp_path / "s_rb_b", monkeypatch, clock, research=stub_research
        )
        journal = sched.ledger.journal
        db_file = sched.ledger.store.path
        monkeypatch.setattr(sched, "_should_check_regime", lambda: False)
        monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
        monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)
        real_connect = sqlite3.connect

        try:
            await sched._tick(clock.now_et)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)

            orig_resolve = Path.resolve

            def _boom_resolve(self_path, *a, **kw):
                if Path(self_path) == Path(db_file):
                    raise OSError(errno.EIO, "io resolve fault", str(db_file))
                return orig_resolve(self_path, *a, **kw)

            monkeypatch.setattr(Path, "resolve", _boom_resolve)
            with pytest.raises(sched_mod.StateUnavailable) as su_exc:
                rs_mod.record_news_deferral_bound(sched.ledger.store, ep_window, now=clock.now_utc(), deferred_s=1500.0)
            assert str(db_file) not in str(su_exc.value)
            assert "io resolve fault" not in str(su_exc.value)

            alerts_log.clear()
            caplog.clear()
            await sched._tick(clock.now_et)
            monkeypatch.setattr(Path, "resolve", orig_resolve)

            exc_alerts_os = [a for a in alerts_log if a[3] == "exception:live_news_deferral"]
            assert len(exc_alerts_os) == 1 and exc_alerts_os[0][2] == "StateUnavailable"
            assert str(db_file) not in caplog.text and "io resolve fault" not in caplog.text
            assert str(db_file) not in json.dumps(alerts_log)
            assert sched._news_deferral is not None and sched._news_deferral.bound_latched is False

            # COMMIT succeeds while busy=True, mode=ro read-back raises raw OSError
            await clock.advance(30)  # 1530s, busy=True
            alerts_log.clear()
            caplog.clear()

            def _ro_os_error(target, *a, **kw):
                if kw.get("uri") and "mode=ro" in str(target):
                    raise OSError(errno.EIO, "ro vfs io error", str(db_file))
                return real_connect(target, *a, **kw)

            monkeypatch.setattr(rs_mod.sqlite3, "connect", _ro_os_error)
            await sched._tick(clock.now_et)
            monkeypatch.setattr(rs_mod.sqlite3, "connect", real_connect)

            assert sched._news_deferral.bound_latched is False
            assert [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"] == []
            assert str(db_file) not in caplog.text and "ro vfs io error" not in caplog.text

            # Next tick (+30s, 1560s, STILL busy=True): ambiguity recovery confirms durability & publishes ONCE
            await clock.advance(30)
            alerts_log.clear()
            await sched._tick(clock.now_et)
            assert sched._news_deferral.bound_latched is True
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 0  # Still busy=True

            # Next tick (+30s, 1590s, busy=False): launches live_news with ZERO duplicate alert or journal
            busy = False
            alerts_log.clear()
            await sched._tick(clock.now_et)
            if "live_news" in sched._job_tasks:
                await sched._job_tasks["live_news"]
                await sched._collect_finished_jobs()

            assert [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"] == []
            bound_j = [
                e for e in journal.read()
                if e.get("kind") == "research.news_deferral"
                and e.get("status") == "bound_exceeded"
                and e.get("window_key") == ep_window
            ]
            assert len(bound_j) == 1
            assert bound_j[0]["deferred_s"] == 1530.0
            assert len(news_runs) == 1
            assert sched._news_deferral is None
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.WARNING):
        asyncio.run(_run())


# ==============================================================================
# R565 Closed-List Regression Suite (56579a9 -> news_defer5)
# Covers B1, Z7-a1..a4, Z7-b, R7-1, Z7-c..e, Z8-R, Z9-1, J0..J2, T7-1(iii),
# A1..A6 (with A2b & A4(iii)), S1, S1b, S2..S4, Z6-1..Z6-3, L1..L7, N1, N2.
# ==============================================================================


def _make_r565_scheduler(
    case_dir: Path,
    monkeypatch,
    clock: FakeLoopClock,
    *,
    busy_ref: list[bool],
    news_runs: list[datetime],
    protection_counter: list[int] | None = None,
    real_alerts: bool = False,
    warning_cooldown_sec: int | None = None,
    max_outbox: int | None = None,
    fsync_all: bool = False,
):
    from stock_agent.alerts import AlertService

    sched, _, alerts_log = build_offline_scheduler(
        case_dir,
        monkeypatch,
        clock,
        research=SimpleNamespace(
            analysis_busy=lambda: busy_ref[0],
            entry_handoff_due=lambda now: False,
            has_fresh_thesis_set=lambda now: True,
            run=lambda kind, *a, **kw: asyncio.sleep(
                0, result=news_runs.append(clock.now_et) or JobOutcome(JobStatus.DONE)
            ),
        ),
    )
    if fsync_all:
        sched.journal._fsync_all = True
    monkeypatch.setattr(sched, "_should_check_regime", lambda: False)
    monkeypatch.setattr(sched, "_schedule_research_catchup", lambda now_et: None)
    monkeypatch.setattr(sched, "_schedule_market_move_sample", lambda now_et: None)
    if protection_counter is not None:
        sched._engine_resumed = True
        sched._last_reconcile_at = clock.now_et
        sched.engine.normalised = True
        monkeypatch.setattr(sched, "_queue_delivery_trims", lambda *a, **kw: asyncio.sleep(0))

        async def _prot_tick():
            protection_counter[0] += 1

        monkeypatch.setattr(sched.engine, "monitor_tick", _prot_tick)
        monkeypatch.setattr(
            sched,
            "_drive_order_lane",
            sched_mod.StockAgentScheduler._drive_order_lane.__get__(sched),
        )
    if real_alerts:
        if warning_cooldown_sec is not None:
            monkeypatch.setattr(
                sched.config, "ALERT_WARNING_COOLDOWN_SEC", warning_cooldown_sec, raising=False
            )
        if max_outbox is not None:
            monkeypatch.setattr(
                sched.config, "ALERT_OUTBOX_MAX_ITEMS", max_outbox, raising=False
            )
        fake_discord = SimpleNamespace(
            token="x",
            channels={"risk": "1", "announcements": "2"},
            build_critical_mention=lambda title: ("", {"parse": []}),
            send_payload_once=lambda ch_id, **kw: asyncio.sleep(
                0,
                result=SimpleNamespace(ok=True, status_code=200, error="", retry_after_sec=None),
            ),
        )
        fake_telegram = SimpleNamespace(enabled=False)
        svc = AlertService(
            sched.config,
            discord=fake_discord,
            telegram=fake_telegram,
            journal=sched.journal,
            outbox_path=case_dir / "alert_outbox.json",
            clock=clock.now_utc,
        )
        sched.alerts = svc
    return sched, alerts_log


async def _step_scheduler_tick(sched, clock: FakeLoopClock) -> None:
    await sched._tick(clock.now_et)
    if sched._order_task is not None:
        await sched._order_task
    if "live_news" in sched._job_tasks:
        await sched._job_tasks["live_news"]
    await sched._collect_finished_jobs()


def _count_z2_records(journal: Journal, ep_window: str, persisted_s: float) -> tuple[int, int]:
    dec_matches = [
        r
        for r in journal.read(kinds={"decision"})
        if r.get("kind") == "decision"
        and r.get("event") == "job_finished"
        and r.get("job") == "live_news_deferral"
        and r.get("window_key") == ep_window
        and r.get("status") == "failed"
        and r.get("intent_ids") == []
        and isinstance(r.get("detail"), dict)
        and set(r["detail"].keys()) == {"reason", "deferred_s"}
        and r["detail"].get("reason") == "deferral_bound_exceeded"
        and not isinstance(r["detail"].get("deferred_s"), bool)
        and r["detail"].get("deferred_s") == persisted_s
    ]
    def_matches = [
        r
        for r in journal.read(kinds={"research.news_deferral"})
        if "detail" not in r
        and r.get("kind") == "research.news_deferral"
        and r.get("status") == "bound_exceeded"
        and r.get("reason") == "deferral_bound_exceeded"
        and r.get("window_key") == ep_window
        and not isinstance(r.get("deferred_s"), bool)
        and r.get("deferred_s") == persisted_s
    ]
    return len(dec_matches), len(def_matches)


def test_b1_completeness_contract_db_and_scheduler(tmp_path, monkeypatch, caplog):
    """B1 (a)-(d): SQL no-op predicate and Python mode=ro read-back enforce ONE finite,
    nonnegative, unambiguous bound contract across BLOB detail_json, 1e999, duplicate 'reason',
    duplicate 'deferred_s', extra keys, missing fields, and scheduler-level repair."""
    import logging

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "b1_db", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        db_file = sched.ledger.store.path
        stamp = clock.now_utc().isoformat()
        record_fn = rs_mod.record_news_deferral_bound
        try:
            malformed_cases: list[tuple[str, object]] = [
                (
                    "b1_a_blob",
                    sqlite3.Binary(b'{"reason":"deferral_bound_exceeded","deferred_s":1500.0}'),
                ),
                (
                    "b1_b_1e999",
                    '{"reason":"deferral_bound_exceeded","deferred_s":1e999}',
                ),
                (
                    "b1_b_int400",
                    '{"reason":"deferral_bound_exceeded","deferred_s":' + ("9" * 400) + "}",
                ),
                (
                    "b1_c_dup_reason_bad_last",
                    '{"reason":"deferral_bound_exceeded","reason":"other","deferred_s":1500.0}',
                ),
                (
                    "b1_c_dup_reason_same",
                    '{"reason":"deferral_bound_exceeded","reason":"deferral_bound_exceeded","deferred_s":1500.0}',
                ),
                (
                    "b1_d_dup_def_bad_last",
                    '{"reason":"deferral_bound_exceeded","deferred_s":1500.0,"deferred_s":"bad"}',
                ),
                (
                    "b1_d_dup_def_num",
                    '{"reason":"deferral_bound_exceeded","deferred_s":1500.0,"deferred_s":1600.0}',
                ),
                (
                    "b1_extra_key",
                    '{"reason":"deferral_bound_exceeded","deferred_s":1500.0,"extra":1}',
                ),
                (
                    "b1_dbl_overflow",
                    '{"reason":"deferral_bound_exceeded","deferred_s":1.7976931348623159e308}',
                ),
                ("b1_empty_obj", "{}"),
                ("b1_missing_def", '{"reason":"deferral_bound_exceeded"}'),
            ]
            for wkey, raw_detail in malformed_cases:
                with sqlite3.connect(db_file) as conn:
                    conn.execute(
                        "INSERT INTO job_runs(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                        "VALUES ('live_news_deferral', ?, 'failed', 1, ?, ?, NULL, ?)",
                        (wkey, stamp, stamp, raw_detail),
                    )
                    conn.commit()
                assert record_fn(sched.ledger.store, wkey, now=clock.now_utc(), deferred_s=1515.5) == (
                    True,
                    True,
                )
                assert record_fn(sched.ledger.store, wkey, now=clock.now_utc(), deferred_s=1888.0) == (
                    True,
                    False,
                )
                with sqlite3.connect(db_file) as conn:
                    row = conn.execute(
                        "SELECT typeof(detail_json), detail_json FROM job_runs WHERE job='live_news_deferral' AND window_key=?",
                        (wkey,),
                    ).fetchone()
                assert row is not None and row[0] == "text"
                assert json.loads(row[1]) == {"reason": "deferral_bound_exceeded", "deferred_s": 1515.5}

            # Valid max-finite IEEE-754 row stays a strict no-op and preserves its bound
            with sqlite3.connect(db_file) as conn:
                conn.execute(
                    "INSERT INTO job_runs(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                    "VALUES ('live_news_deferral', 'b1_max_finite', 'failed', 1, ?, ?, NULL, ?)",
                    (stamp, stamp, '{"reason":"deferral_bound_exceeded","deferred_s":1.7976931348623157e308}'),
                )
                conn.commit()
            assert record_fn(
                sched.ledger.store, "b1_max_finite", now=clock.now_utc(), deferred_s=1500.0
            ) == (True, False)
        finally:
            sched.ledger.store.close()

        # Scheduler-level end-to-end across all four B1 shapes (a)-(d)
        sched_shapes = [
            ("sched_blob", sqlite3.Binary(b'{"reason":"deferral_bound_exceeded","deferred_s":1500.0}')),
            ("sched_1e999", '{"reason":"deferral_bound_exceeded","deferred_s":1e999}'),
            ("sched_dup_r", '{"reason":"deferral_bound_exceeded","reason":"wrong","deferred_s":1500.0}'),
            ("sched_dup_d", '{"reason":"deferral_bound_exceeded","deferred_s":1500.0,"deferred_s":true}'),
        ]
        for idx, (label, bad_payload) in enumerate(sched_shapes):
            s_clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
            s_busy = [True]
            s_runs: list[datetime] = []
            s_sched, s_alerts = _make_r565_scheduler(
                tmp_path / f"b1_{idx}_{label}",
                monkeypatch,
                s_clock,
                busy_ref=s_busy,
                news_runs=s_runs,
            )
            try:
                await _step_scheduler_tick(s_sched, s_clock)
                ep_win = s_sched._news_deferral.first_window
                s_stamp = s_clock.now_utc().isoformat()
                with sqlite3.connect(s_sched.ledger.store.path) as conn:
                    conn.execute(
                        "INSERT INTO job_runs(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                        "VALUES ('live_news_deferral', ?, 'failed', 1, ?, ?, NULL, ?)",
                        (ep_win, s_stamp, s_stamp, bad_payload),
                    )
                    conn.commit()
                await s_clock.advance(1500)
                s_busy[0] = False
                await _step_scheduler_tick(s_sched, s_clock)
                assert len(s_runs) == 1
                assert s_sched._news_deferral is None
                assert _count_z2_records(s_sched.journal, ep_win, 1500.0) == (1, 1)
                assert len([a for a in s_alerts if a[3] == f"news-deferral-bound:{ep_win}"]) == 1
                assert [a for a in s_alerts if a[3] == "exception:live_news_deferral"] == []
            finally:
                s_sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_n1_no_orig_record_news_deferral_bound_seam():
    """N1: monkeypatch-identity seam _ORIG_RECORD_NEWS_DEFERRAL_BOUND is removed from scheduler.py."""
    assert not hasattr(sched_mod, "_ORIG_RECORD_NEWS_DEFERRAL_BOUND")
    assert not hasattr(sched_mod, "record_news_deferral_bound")


def test_n2_expiry_journal_append_returns_none_preserves_cancel_fallback(tmp_path, monkeypatch, caplog):
    """N2 + NG-3: when real Journal.append catches ENOSPC and returns None without raising at
    either the first expiry site (research_pipeline.py:510-519, _record_cancel_unresolved_sync)
    or the second expiry site (_warn_expiry_issue), unresolved_journaled stays False so a
    subsequent fallback writes the research.news_expiry record once."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    def _run_first_site() -> None:
        site1_dir = tmp_path / "n2_first_site"
        now_et = datetime(2026, 11, 27, 10, 0, tzinfo=ET)
        now_utc = now_et.astimezone(UTC)
        cfg = make_settings()
        journal = Journal(site1_dir / "journal", clock=lambda: now_utc)
        state = StateStore(site1_dir / "state.db", journal, clock=lambda: now_utc)
        state.open()
        try:
            rstore = ResearchStore(state, cfg)
            clock_ns = SimpleNamespace(now_utc=lambda: now_utc)
            ledger = make_ledger(state, journal, clock_ns)
            gate = ResearchGate(
                ledger, SimpleNamespace(research_entry_blockers=lambda *_: ()), cfg
            )
            cal = OfflineCalendar(now_et, open_market=True)
            pipe = ResearchPipeline(
                cfg,
                ledger,
                cal,
                SimpleNamespace(),
                rstore,
                SimpleNamespace(),
                gate,
                clock=lambda: now_utc,
                focus=lambda **_: (),
                daily_focus=lambda **_: (),
                directives=lambda **_: {},
            )
            ns = rp_mod._NewsRunState(timer_b=None, task=None, pre_cancels=0)
            real_os_write = journal_mod.os.write
            fail_first = True

            def _enospc_site1(fd: int, buf: bytes | memoryview) -> int:
                nonlocal fail_first
                if fail_first and b'"kind":"research.news_expiry"' in bytes(buf):
                    fail_first = False
                    raise OSError(errno.ENOSPC, "enospc site1")
                return real_os_write(fd, buf)

            with monkeypatch.context() as mp:
                mp.setattr(journal_mod.os, "write", _enospc_site1)
                pipe._record_cancel_unresolved_sync(
                    ns,
                    reason="work_time_budget_unresolved",
                    work_key="story-n2-site1",
                )
                assert ns.unresolved_journaled is False
                assert [
                    e for e in journal.read() if e.get("kind") == "research.news_expiry"
                ] == []

                # Subsequent sync fallback after ENOSPC clears writes the single record and sets receipt
                pipe._record_cancel_unresolved_sync(
                    ns,
                    reason="work_time_budget_unresolved",
                    work_key="story-n2-site1",
                )
                assert ns.unresolved_journaled is True
                events = [
                    e for e in journal.read() if e.get("kind") == "research.news_expiry"
                ]
                assert len(events) == 1
                assert events[0]["work_key"] == "story-n2-site1"
                assert events[0]["reason"] == "work_time_budget_unresolved"

                # Third call does not duplicate once unresolved_journaled is True
                pipe._record_cancel_unresolved_sync(
                    ns,
                    reason="work_time_budget_unresolved",
                    work_key="story-n2-site1",
                )
                assert (
                    len([e for e in journal.read() if e.get("kind") == "research.news_expiry"])
                    == 1
                )
        finally:
            state.close()

    with caplog.at_level(logging.WARNING):
        _run_first_site()
        asyncio.run(
            _r040_expiry_case(
                tmp_path / "n2_story_cancel",
                monkeypatch,
                caplog,
                lane="story",
                trigger="task_cancel",
                journal_fail_once=True,
            )
        )


def test_t7_1_iii_journal_append_regression_and_additive_contract(tmp_path, monkeypatch):
    """T7-1(iii) + additive guard: untouched Journal.append preserves exact wire format,
    int|None return contract on ENOSPC/close/fsync errors, health().errors increments, and
    single os.fsync on _DURABLE_KINDS ('order'), while Journal.append_outcome is additive."""
    import errno
    from datetime import timezone
    import stock_agent.journal as journal_mod

    assert hasattr(Journal, "append_outcome"), "Journal.append_outcome must exist"
    fixed_now = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc)
    j = Journal(tmp_path / "j_t71", clock=lambda: fixed_now)

    fsync_fds: list[int] = []
    real_fsync = journal_mod.os.fsync
    monkeypatch.setattr(
        journal_mod.os,
        "fsync",
        lambda fd: fsync_fds.append(fd) or real_fsync(fd),
    )

    seq1 = j.append("order", symbol="AAPL", qty=5)
    assert seq1 == 1
    assert len(fsync_fds) == 1
    expected_rec = {
        "seq": 1,
        "ts": fixed_now.isoformat(),
        "kind": "order",
        "v": journal_mod.SCHEMA_V,
        "symbol": "AAPL",
        "qty": 5,
    }
    expected_line = (
        json.dumps(
            expected_rec,
            default=journal_mod._default,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    raw_bytes = j.path_for(fixed_now).read_bytes()
    assert raw_bytes == expected_line
    assert j.health().errors == 0 and j.health().ok is True

    real_write = journal_mod.os.write
    real_close = journal_mod.os.close

    # 1) os.write ENOSPC -> None, errors == 1
    monkeypatch.setattr(
        journal_mod.os,
        "write",
        lambda fd, b: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")),
    )
    assert j.append("decision", event="x") is None
    assert j.health().errors == 1 and j.health().ok is False
    monkeypatch.setattr(journal_mod.os, "write", real_write)

    # 2) os.close failure -> None, errors == 2
    def _fail_close(fd: int) -> None:
        real_close(fd)
        raise OSError(errno.EIO, "close err")

    monkeypatch.setattr(journal_mod.os, "close", _fail_close)
    assert j.append("decision", event="y") is None
    assert j.health().errors == 2 and j.health().ok is False
    monkeypatch.setattr(journal_mod.os, "close", real_close)

    # 3) os.fsync failure on durable 'order' -> None, errors == 3
    monkeypatch.setattr(
        journal_mod.os,
        "fsync",
        lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "fsync err")),
    )
    assert j.append("order", symbol="MSFT") is None
    assert j.health().errors == 3 and j.health().ok is False


def test_z7_a1_first_write_enospc_decision_leg(tmp_path, monkeypatch):
    """Z7-a1 + 94a83bc2 item 6: first-write ENOSPC on decision leg returns NO_BYTES, opens with
    O_WRONLY|O_CREAT|O_APPEND and mode 0o600, closes fd, leaves episode unlatched with no alert
    or launch, and retries on the next tick with original window and persisted seconds."""
    import errno
    import os
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_a1", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            open_calls: list[tuple[int, int]] = []
            opened_fds: list[int] = []
            closed_fds: list[int] = []
            outcomes: list[tuple[str, object]] = []
            real_open = journal_mod.os.open
            real_write = journal_mod.os.write
            real_close = journal_mod.os.close
            orig_append_outcome = getattr(sched.journal, "append_outcome", None)
            assert orig_append_outcome is not None

            def _spy_open(path, flags, mode=0o777):
                fd = real_open(path, flags, mode)
                open_calls.append((flags, mode))
                opened_fds.append(fd)
                return fd

            def _spy_close(fd: int) -> None:
                closed_fds.append(fd)
                real_close(fd)

            fail_once = True

            def _enospc_first(fd: int, buf: bytes | memoryview) -> int:
                nonlocal fail_once
                if fail_once:
                    fail_once = False
                    raise OSError(errno.ENOSPC, "no space")
                return real_write(fd, buf)

            def _spy_outcome(kind: str, /, **fields):
                res = orig_append_outcome(kind, **fields)
                outcomes.append((kind, res))
                return res

            monkeypatch.setattr(journal_mod.os, "open", _spy_open)
            monkeypatch.setattr(journal_mod.os, "close", _spy_close)
            monkeypatch.setattr(journal_mod.os, "write", _enospc_first)
            monkeypatch.setattr(sched.journal, "append_outcome", _spy_outcome)

            await _step_scheduler_tick(sched, clock)
            expected_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            assert open_calls == [(expected_flags, 0o600)]
            assert opened_fds == closed_fds
            assert len(outcomes) == 1
            assert outcomes[0][0] == "decision" and repr(outcomes[0][1]) == "NO_BYTES"
            assert sched._news_deferral is not None
            assert sched._news_deferral.bound_latched is False
            assert sched._news_deferral.bound_published is False
            assert alerts_log == []
            assert news_runs == []

            await clock.advance(30)  # 1530s; persisted bound must remain 1500.0
            await _step_scheduler_tick(sched, clock)
            assert opened_fds == closed_fds
            assert [k for k, _ in outcomes] == ["decision", "decision", "research.news_deferral"]
            assert repr(outcomes[1][1]).startswith("ACK(")
            assert repr(outcomes[2][1]).startswith("ACK(")
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            bound_alerts = [a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]
            assert len(bound_alerts) == 1 and "deferred_s=1500.0" in bound_alerts[0][2]
            assert len(news_runs) == 1
            assert sched._news_deferral is None
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_z7_a2_first_write_enospc_research_leg(tmp_path, monkeypatch):
    """Z7-a2: decision leg ACKs once while research.news_deferral hits first-write ENOSPC (NO_BYTES);
    next tick does not re-append decision and converges to one Z-2 record per leg, one alert, one launch."""
    import errno
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_a2", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_write = journal_mod.os.write
            real_open = journal_mod.os.open
            real_close = journal_mod.os.close
            opened: list[int] = []
            closed: list[int] = []
            outcomes: list[tuple[str, str]] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None
            fail_research_once = True

            def _write_hook(fd: int, buf: bytes | memoryview) -> int:
                nonlocal fail_research_once
                if fail_research_once and b'"kind":"research.news_deferral"' in bytes(buf):
                    fail_research_once = False
                    raise OSError(errno.ENOSPC, "no space")
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "open", lambda p, f, m=0o777: opened.append(1) or real_open(p, f, m))
            monkeypatch.setattr(journal_mod.os, "close", lambda fd: closed.append(1) or real_close(fd))
            monkeypatch.setattr(journal_mod.os, "write", _write_hook)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (res := orig_ao(kind, **kw), outcomes.append((kind, repr(res))))[0],
            )

            seq0 = sched.journal._seq or 0
            await _step_scheduler_tick(sched, clock)
            assert len(opened) == len(closed)
            assert outcomes == [("decision", f"ACK({seq0 + 1})"), ("research.news_deferral", "NO_BYTES")]
            assert sched._news_deferral.bound_latched is False
            assert alerts_log == [] and news_runs == []

            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert len(opened) == len(closed)
            assert outcomes == [
                ("decision", f"ACK({seq0 + 1})"),
                ("research.news_deferral", "NO_BYTES"),
                ("research.news_deferral", f"ACK({seq0 + 2})"),
            ]
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_z7_a3_os_open_eacces_no_bytes_then_converges(tmp_path, monkeypatch):
    """Z7-a3: os.open EACCES returns NO_BYTES without burning seq, blocks latch/alert/launch,
    and converges on the next tick."""
    import errno
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_a3", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_open = journal_mod.os.open
            fail_open = True
            outcomes: list[str] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _open_eacces(path, flags, mode=0o777):
                nonlocal fail_open
                if fail_open:
                    fail_open = False
                    raise OSError(errno.EACCES, "denied")
                return real_open(path, flags, mode)

            monkeypatch.setattr(journal_mod.os, "open", _open_eacces)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), outcomes.append(repr(r)))[0],
            )

            seq0 = sched.journal._seq or 0
            await _step_scheduler_tick(sched, clock)
            assert outcomes == ["NO_BYTES"]
            assert sched._news_deferral.bound_latched is False
            assert alerts_log == [] and news_runs == []

            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert outcomes == ["NO_BYTES", f"ACK({seq0 + 1})", f"ACK({seq0 + 2})"]
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_z7_a4_no_bytes_twice_then_converges(tmp_path, monkeypatch):
    """Z7-a4: NO_BYTES twice in succession, then success on third tick, produces one Z-2 record per leg."""
    import errno
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_a4", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_write = journal_mod.os.write
            remaining_enospc = 2
            outcomes: list[str] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _twice_enospc(fd: int, buf: bytes | memoryview) -> int:
                nonlocal remaining_enospc
                if remaining_enospc > 0:
                    remaining_enospc -= 1
                    raise OSError(errno.ENOSPC, "no space")
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "write", _twice_enospc)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), outcomes.append(repr(r)))[0],
            )

            seq0 = sched.journal._seq or 0
            await _step_scheduler_tick(sched, clock)
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert outcomes == ["NO_BYTES", "NO_BYTES"]
            assert alerts_log == [] and news_runs == []

            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert outcomes == ["NO_BYTES", "NO_BYTES", f"ACK({seq0 + 1})", f"ACK({seq0 + 2})"]
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_z7_b_os_close_failure_unknown_confirmed_by_readback(tmp_path, monkeypatch):
    """Z7-b: complete line written, then os.close raises -> UNKNOWN with seq burned;
    next tick's positive Z-2 read confirms the leg without re-calling append_outcome for it,
    and next plain append gets burned_seq + 1."""
    import errno
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_b", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_close = journal_mod.os.close
            fail_close_once = True
            ao_calls: list[tuple[str, str]] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _close_boom(fd: int) -> None:
                nonlocal fail_close_once
                real_close(fd)
                if fail_close_once:
                    fail_close_once = False
                    raise OSError(errno.EIO, "close eio")

            monkeypatch.setattr(journal_mod.os, "close", _close_boom)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
            )

            seq0 = sched.journal._seq or 0
            await _step_scheduler_tick(sched, clock)
            assert ao_calls == [("decision", "UNKNOWN")]
            assert sched._news_deferral.bound_latched is False
            assert alerts_log == [] and news_runs == []

            # Another caller appends before tick 2: receives burned_seq + 1 == seq0 + 2 (no duplicate seq)
            other_seq = sched.journal.append("heartbeat", note="probe")
            assert other_seq == seq0 + 2

            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            # decision confirmed via read-back without a second append_outcome("decision", ...)
            assert ao_calls == [("decision", "UNKNOWN"), ("research.news_deferral", f"ACK({seq0 + 3})")]
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            seqs = [r["seq"] for r in sched.journal.read()]
            assert len(seqs) == len(set(seqs))
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_r7_1_close_failure_plus_unreadable_journal_six_ticks_and_tick3_recovery(
    tmp_path, monkeypatch, caplog
):
    """R7-1 (83d71f31 + 2f796576):
    Subcase 1: complete line written, os.close fails -> UNKNOWN, then stock_agent.journal.open
    raises OSError across N = 6 market-open ticks: strictly one scheduler WARNING, zero further
    append_outcome calls, zero admissions/launches, bound_latched False, protection advances on every tick.
    Subcase 2: open restored at tick 3 -> confirms by exact Z-2 match, no second warning, one record
    per leg on disk, one admission and one launch."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    async def _run_case(case_name: str, *, restore_at_tick: int | None) -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / case_name,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        report_exc_calls: list[tuple[str, Exception]] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda where, exc, **kw: asyncio.sleep(0, result=report_exc_calls.append((where, exc))),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_close = journal_mod.os.close
            fail_close = True
            unreadable = True
            ao_calls: list[str] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _close_fail_once(fd: int) -> None:
                nonlocal fail_close
                real_close(fd)
                if fail_close:
                    fail_close = False
                    raise OSError(errno.EIO, "close fail")

            def _unreadable_open(file, *a, **kw):
                if unreadable and str(sched.journal.directory) in str(file):
                    raise OSError(errno.EIO, "unreadable journal")
                return open(file, *a, **kw)

            monkeypatch.setattr(journal_mod.os, "close", _close_fail_once)
            monkeypatch.setattr(journal_mod, "open", _unreadable_open, raising=False)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append(kind))[0],
            )

            caplog.clear()
            total_ticks = 6 if restore_at_tick is None else 3
            for tick_idx in range(1, total_ticks + 1):
                if restore_at_tick is not None and tick_idx == restore_at_tick:
                    unreadable = False
                prot_before = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == prot_before + 1
                if restore_at_tick is None or tick_idx < restore_at_tick:
                    assert ao_calls == ["decision"]
                    assert sched._news_deferral.bound_latched is False
                    assert alerts_log == []
                    assert news_runs == []
                    assert report_exc_calls == []
                await clock.advance(30)

            sched_warns = [
                r
                for r in caplog.records
                if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
            ]
            assert len(sched_warns) == 1
            assert (
                sched_warns[0].getMessage()
                == f"live_news blocked: deferral journal leg unconfirmed: window={ep_window} leg=decision"
            )
            assert sched_warns[0].exc_info is None

            if restore_at_tick is not None:
                assert ao_calls == ["decision", "research.news_deferral"]
                assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
                assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
                assert len(news_runs) == 1
            else:
                unreadable = False
                assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 0)
        finally:
            monkeypatch.delattr(journal_mod, "open", raising=False)
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run_case("r7_1_six_ticks", restore_at_tick=None))
        asyncio.run(_run_case("r7_1_recover_tick3", restore_at_tick=3))


def test_z7_c_partial_write_then_enospc_unknown_six_ticks(tmp_path, monkeypatch, caplog):
    """Z7-c (83d71f31 + 2f796576): partial write count (> 0) followed by ENOSPC returns UNKNOWN,
    torn line is skipped by read, and across N = 6 market-open ticks: 1 warning total, 0 retries,
    0 alerts/launches, bound_latched False, protection advances every tick."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_c",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        report_exc: list[object] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda *a, **kw: asyncio.sleep(0, result=report_exc.append(a)),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_write = journal_mod.os.write
            step = 0
            ao_calls: list[tuple[str, str]] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _partial_then_enospc(fd: int, buf: bytes | memoryview) -> int:
                nonlocal step
                step += 1
                if step == 1:
                    chunk = bytes(buf)[:14]
                    return real_write(fd, chunk)
                if step == 2:
                    raise OSError(errno.ENOSPC, "torn enospc")
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "write", _partial_then_enospc)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
            )

            caplog.clear()
            for _ in range(6):
                p0 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p0 + 1
                assert sched._news_deferral.bound_latched is False
                await clock.advance(30)

            assert ao_calls == [("decision", "UNKNOWN")]
            assert list(sched.journal.read(kinds={"decision"})) == []
            assert alerts_log == [] and news_runs == [] and report_exc == []
            sched_warns = [
                r
                for r in caplog.records
                if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
            ]
            assert len(sched_warns) == 1
            assert (
                sched_warns[0].getMessage()
                == f"live_news blocked: deferral journal leg unconfirmed: window={ep_window} leg=decision"
            )
            assert sched_warns[0].exc_info is None
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_z7_d_first_write_eio_unknown_six_ticks(tmp_path, monkeypatch, caplog):
    """Z7-d (83d71f31 + 2f796576): first-write EIO with zero bytes returns UNKNOWN; across N = 6
    market-open ticks: 1 warning total, 0 retries, 0 alerts/launches, protection advances every tick."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_d",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        report_exc: list[object] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda *a, **kw: asyncio.sleep(0, result=report_exc.append(a)),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_write = journal_mod.os.write
            fail_once = True
            ao_calls: list[tuple[str, str]] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _eio_first(fd: int, buf: bytes | memoryview) -> int:
                nonlocal fail_once
                if fail_once:
                    fail_once = False
                    raise OSError(errno.EIO, "first write eio")
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "write", _eio_first)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
            )

            caplog.clear()
            for _ in range(6):
                p0 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p0 + 1
                assert sched._news_deferral.bound_latched is False
                await clock.advance(30)

            assert ao_calls == [("decision", "UNKNOWN")]
            assert alerts_log == [] and news_runs == [] and report_exc == []
            sched_warns = [
                r
                for r in caplog.records
                if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
            ]
            assert len(sched_warns) == 1
            assert (
                sched_warns[0].getMessage()
                == f"live_news blocked: deferral journal leg unconfirmed: window={ep_window} leg=decision"
            )
            assert sched_warns[0].exc_info is None
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_z7_e_maybe_compress_failure_unknown_confirmed_by_readback(tmp_path, monkeypatch):
    """Z7-e: _maybe_compress raise after os.close returns UNKNOWN with seq burned; file is readable
    so next tick confirms via positive Z-2 read with no second write."""
    import errno

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "z7_e", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            orig_mc = sched.journal._maybe_compress
            fail_mc = True
            ao_calls: list[tuple[str, str]] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _boom_mc(now):
                nonlocal fail_mc
                if fail_mc:
                    fail_mc = False
                    raise OSError(errno.EIO, "compress boom")
                return orig_mc(now)

            monkeypatch.setattr(sched.journal, "_maybe_compress", _boom_mc)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
            )

            seq0 = sched.journal._seq or 0
            await _step_scheduler_tick(sched, clock)
            assert ao_calls == [("decision", "UNKNOWN")]
            assert sched._news_deferral.bound_latched is False
            assert alerts_log == [] and news_runs == []

            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert ao_calls == [("decision", "UNKNOWN"), ("research.news_deferral", f"ACK({seq0 + 2})")]
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_z8_r_day_rollover_clears_blocked_episode_after_z7_c_and_z7_d(tmp_path, monkeypatch):
    """Z8-R (2f796576): after N = 6 blocked ticks on permanent UNKNOWN cases Z7-c and Z7-d,
    the first market-open tick of the next trading day clears the old episode with zero carryover
    and zero appends for the old window, and launches live_news once normally."""
    import errno
    import stock_agent.journal as journal_mod

    async def _run_mode(mode: str, *, day2_busy: bool) -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / f"z8_r_{mode}_{day2_busy}",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
        )
        try:
            await _step_scheduler_tick(sched, clock)
            old_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            real_write = journal_mod.os.write
            step = 0
            ao_windows: list[str] = []
            orig_ao = getattr(sched.journal, "append_outcome", None)
            assert orig_ao is not None

            def _fault_write(fd: int, buf: bytes | memoryview) -> int:
                nonlocal step
                step += 1
                if mode == "z7_c":
                    if step == 1:
                        return real_write(fd, bytes(buf)[:10]) + 0
                    if step == 2:
                        raise OSError(errno.ENOSPC, "enospc")
                elif mode == "z7_d" and step == 1:
                    raise OSError(errno.EIO, "eio")
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "write", _fault_write)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (
                    ao_windows.append(str(kw.get("window_key", ""))),
                    orig_ao(kind, **kw),
                )[1],
            )

            for _ in range(6):
                await _step_scheduler_tick(sched, clock)
                await clock.advance(30)
            assert news_runs == []
            assert ao_windows == [old_window]
            monkeypatch.setattr(journal_mod.os, "write", real_write)

            # Advance to next trading day (Monday 2026-11-30 10:00 ET)
            target_et = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
            delta_s = (target_et - clock.now_et).total_seconds()
            busy[0] = day2_busy
            await clock.advance(delta_s)
            sched.calendar.session = Session(
                target_et.date(),
                target_et.replace(hour=9, minute=30),
                target_et.replace(hour=16, minute=0),
            )
            await _step_scheduler_tick(sched, clock)

            assert ao_windows == [old_window]  # zero appends for old window on rollover
            if not day2_busy:
                assert sched._news_deferral is None
                assert len(news_runs) == 1
            else:
                ep2 = sched._news_deferral
                assert ep2 is not None
                assert ep2.day_key == "2026-11-30"
                assert ep2.first_window.startswith("2026-11-30:")
                assert ep2.persisted_deferred_s is None
                assert ep2.decision_warned is False and ep2.deferral_warned is False
        finally:
            sched.ledger.store.close()

    asyncio.run(_run_mode("z7_c", day2_busy=False))
    asyncio.run(_run_mode("z7_d", day2_busy=False))
    asyncio.run(_run_mode("z7_d", day2_busy=True))


def test_z9_1_seq_burn_on_unknown_no_burn_on_no_bytes_and_ack(tmp_path, monkeypatch):
    """Z9-1 (2f796576):
    - Every UNKNOWN row (first-write EIO, first-write 0 return, partial+ENOSPC, os.fsync on
      fsync_all=True, os.close, _maybe_compress) burns reserved seq so next append() returns seq + 1.
    - Every NO_BYTES row (first-write ENOSPC with 0 bytes, os.open EACCES, mkdir) does NOT burn seq
      so next append() returns reserved seq itself.
    - ACK returns seq and next append() returns seq + 1."""
    import errno
    from datetime import timezone
    import stock_agent.journal as journal_mod

    assert hasattr(Journal, "append_outcome"), "Journal.append_outcome required"
    fixed_now = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)

    unknown_cases = [
        "first_write_eio",
        "first_write_zero",
        "partial_then_enospc",
        "fsync_fail",
        "close_fail",
        "compress_fail",
    ]
    for case in unknown_cases:
        j = Journal(tmp_path / f"z9_unk_{case}", clock=lambda: fixed_now, fsync_all=(case == "fsync_fail"))
        assert j.append("seed", x=1) == 1  # reserved seq for append_outcome is 2
        with monkeypatch.context() as mp:
            real_w = journal_mod.os.write
            real_c = journal_mod.os.close
            if case == "first_write_eio":
                mp.setattr(
                    journal_mod.os,
                    "write",
                    lambda fd, b: (_ for _ in ()).throw(OSError(errno.EIO, "eio")),
                )
            elif case == "first_write_zero":
                mp.setattr(journal_mod.os, "write", lambda fd, b: 0)
            elif case == "partial_then_enospc":
                calls = 0

                def _pw(fd: int, b: bytes | memoryview) -> int:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return real_w(fd, bytes(b)[:8])
                    raise OSError(errno.ENOSPC, "enospc")

                mp.setattr(journal_mod.os, "write", _pw)
            elif case == "fsync_fail":
                mp.setattr(
                    journal_mod.os,
                    "fsync",
                    lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "fsync")),
                )
            elif case == "close_fail":
                def _cf(fd: int) -> None:
                    real_c(fd)
                    raise OSError(errno.EIO, "close")

                mp.setattr(journal_mod.os, "close", _cf)
            elif case == "compress_fail":
                mp.setattr(
                    j,
                    "_maybe_compress",
                    lambda now: (_ for _ in ()).throw(OSError(errno.EIO, "gzip")),
                )
            out = j.append_outcome("decision", event="job_finished")
            assert repr(out) == "UNKNOWN", case
        assert j.append("after", case=case) == 3, f"{case} must burn seq=2"

    no_bytes_cases = ["first_write_enospc", "open_eacces", "mkdir_fail"]
    for case in no_bytes_cases:
        j = Journal(tmp_path / f"z9_nb_{case}", clock=lambda: fixed_now)
        assert j.append("seed", x=1) == 1  # next reserved seq is 2
        with monkeypatch.context() as mp:
            if case == "first_write_enospc":
                mp.setattr(
                    journal_mod.os,
                    "write",
                    lambda fd, b: (_ for _ in ()).throw(OSError(errno.ENOSPC, "enospc")),
                )
            elif case == "open_eacces":
                mp.setattr(
                    journal_mod.os,
                    "open",
                    lambda p, f, m=0o777: (_ for _ in ()).throw(OSError(errno.EACCES, "eacces")),
                )
            elif case == "mkdir_fail":
                mp.setattr(
                    journal_mod.Path,
                    "mkdir",
                    lambda self_p, *a, **kw: (_ for _ in ()).throw(OSError(errno.EROFS, "rofs")),
                )
            out = j.append_outcome("decision", event="job_finished")
            assert repr(out) == "NO_BYTES", case
        assert j.append("after", case=case) == 2, f"{case} must not burn seq=2"

    j_ack = Journal(tmp_path / "z9_ack", clock=lambda: fixed_now)
    assert j_ack.append("seed", x=1) == 1
    out_ack = j_ack.append_outcome("decision", event="job_finished")
    assert repr(out_ack) == "ACK(2)"
    assert j_ack.append("after", ok=True) == 3


def test_j0_real_journal_roundtrip_confirms_both_legs(tmp_path, monkeypatch):
    """J0 (a0d146b9): real Journal.append round trip with seq, ts, kind, v envelope confirms
    both legs via Z-2 read-back without re-appending duplicate records."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "j0", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            # Pre-write genuine round-trip records using untouched Journal.append
            sched.journal.append(
                "decision",
                event="job_finished",
                job="live_news_deferral",
                window_key=ep_window,
                status="failed",
                intent_ids=[],
                detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0},
            )
            sched.journal.append(
                "research.news_deferral",
                status="bound_exceeded",
                reason="deferral_bound_exceeded",
                window_key=ep_window,
                deferred_s=1500.0,
            )

            await _step_scheduler_tick(sched, clock)
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            assert len(
                [r for r in sched.journal.read(kinds={"decision"}) if r.get("job") == "live_news_deferral"]
            ) == 1
            assert len(
                [
                    r
                    for r in sched.journal.read(kinds={"research.news_deferral"})
                    if r.get("status") == "bound_exceeded"
                ]
            ) == 1
            assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_j1_forged_non_matches_rejected_and_canonical_leg_appended_once(tmp_path, monkeypatch):
    """J1 (a0d146b9): forged near-miss decision and research.news_deferral records in real Journal
    never confirm a leg, and the scheduler appends its own canonical leg once."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "j1", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            j = sched.journal
            # Forged decision non-matches
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail="not-a-dict")
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0, "extra": 1})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail={"reason": "deferral_bound_exceeded"})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail={"reason": "deferral_bound_exceeded", "deferred_s": True})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail={"reason": "deferral_bound_exceeded", "deferred_s": "1500.0"})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail={"reason": "deferral_bound_exceeded", "deferred_s": 1499.0})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=["x"], detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key="2026-11-27:09:35", status="failed", intent_ids=[], detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="done", intent_ids=[], detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})
            j.append("decision", event="job_finished", job="live_news_deferral", window_key=ep_window, status="failed", intent_ids=[], detail={"reason": "other", "deferred_s": 1500.0})

            # Forged research.news_deferral non-matches
            j.append("research.news_deferral", status="bound_exceeded", reason="deferral_bound_exceeded", window_key=ep_window, deferred_s=1500.0, detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0})
            j.append("research.news_deferral", status="deferred", reason="deferral_bound_exceeded", window_key=ep_window, deferred_s=1500.0)
            j.append("research.news_deferral", status="bound_exceeded", reason="other", window_key=ep_window, deferred_s=1500.0)
            j.append("research.news_deferral", status="bound_exceeded", reason="deferral_bound_exceeded", window_key=ep_window, deferred_s=True)
            j.append("research.news_deferral", status="bound_exceeded", reason="deferral_bound_exceeded", window_key=ep_window, deferred_s="1500.0")
            j.append("research.news_deferral", status="bound_exceeded", reason="deferral_bound_exceeded", window_key=ep_window, deferred_s=1501.0)
            j.append("research.news_deferral", status="bound_exceeded", reason="deferral_bound_exceeded", window_key="2026-11-27:09:35", deferred_s=1500.0)
            # Also inject raw NaN JSON line on disk to test NaN rejection
            with j.path_for(clock.now_utc()).open("a", encoding="utf-8") as fh:
                fh.write(
                    f'{{"seq":99,"ts":"{clock.now_utc().isoformat()}","kind":"research.news_deferral","v":1,'
                    f'"status":"bound_exceeded","reason":"deferral_bound_exceeded","window_key":"{ep_window}","deferred_s":NaN}}\n'
                )

            assert _count_z2_records(j, ep_window, 1500.0) == (0, 0)
            ao_calls: list[str] = []
            orig_ao = getattr(j, "append_outcome", None)
            assert orig_ao is not None
            monkeypatch.setattr(
                j,
                "append_outcome",
                lambda kind, /, **kw: (ao_calls.append(kind), orig_ao(kind, **kw))[1],
            )

            await _step_scheduler_tick(sched, clock)
            assert ao_calls == ["decision", "research.news_deferral"]
            assert _count_z2_records(j, ep_window, 1500.0) == (1, 1)
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_j2_journal_read_always_scoped_to_deferral_kinds(tmp_path, monkeypatch):
    """J2 (a0d146b9): spy on Journal.read asserts every scheduler read passes kinds as a non-empty
    subset of {'decision', 'research.news_deferral'}, never None."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "j2", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            seen_kinds: list[object] = []
            orig_read = sched.journal.read

            def _spy_read(kinds=None, since=None):
                seen_kinds.append(kinds)
                return orig_read(kinds=kinds, since=since)

            monkeypatch.setattr(sched.journal, "read", _spy_read)
            monkeypatch.setattr(
                sched.journal,
                "health",
                lambda: (_ for _ in ()).throw(AssertionError("scheduler must never call journal.health()")),
            )

            await _step_scheduler_tick(sched, clock)
            await clock.advance(1500)
            busy[0] = False
            await _step_scheduler_tick(sched, clock)

            assert len(seen_kinds) >= 2
            allowed = {"decision", "research.news_deferral"}
            for kset in seen_kinds:
                assert isinstance(kset, set) and len(kset) >= 1 and kset <= allowed
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_a1_real_alert_service_capacity_false_then_admits(tmp_path, monkeypatch):
    """A1 (51b0e12c): real AlertService capacity rejection returns False, service rolls back
    active_keys (helper removes nothing), episode stays unconfirmed with no launch; after capacity
    frees, next tick admits once and launches."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "a1",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
            max_outbox=2,
        )
        svc = sched.alerts
        try:
            assert svc.alert("critical", "c1", "b1", key="crit:1") is True
            assert svc.alert("critical", "c2", "b2", key="crit:2") is True
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            await clock.advance(1500)
            busy[0] = False

            await _step_scheduler_tick(sched, clock)
            assert exact_key not in svc.active_keys
            assert [it for it in svc.outbox if it.event.key == exact_key] == []
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert news_runs == []

            # Free capacity via real flush of critical items
            flushed = await svc.flush()
            assert flushed == 2
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)

            queued = [it for it in svc.outbox if it.event.key == exact_key]
            j_alerts = [
                r
                for r in sched.journal.read()
                if r.get("kind") == "alert" and r.get("key") == exact_key
            ]
            assert len(queued) == 1
            if j_alerts:
                assert len(j_alerts) == 1
            assert len(news_runs) == 1
            assert sched._news_deferral is None
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_a2_real_alert_service_make_room_raise_fresh_key_rolled_back(tmp_path, monkeypatch):
    """A2 (51b0e12c): one-shot raise from _make_room_for when exact key was absent beforehand:
    AlertService leaves a newly added active_keys entry, helper removes ONLY that entry, episode
    stays unconfirmed with no launch, and next tick within cooldown admits once and launches."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "a2",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        svc = sched.alerts
        try:
            assert svc.alert("warning", "unrelated", "body", key="unrelated:key") is True
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            assert exact_key not in svc.active_keys
            await clock.advance(1500)
            busy[0] = False

            orig_make_room = svc._make_room_for
            fail_once = True

            def _boom_room(sev):
                nonlocal fail_once
                if fail_once:
                    fail_once = False
                    assert exact_key in svc.active_keys  # installed at alerts.py:528 before raise
                    raise RuntimeError("make room fault")
                return orig_make_room(sev)

            monkeypatch.setattr(svc, "_make_room_for", _boom_room)
            await _step_scheduler_tick(sched, clock)

            assert exact_key not in svc.active_keys
            assert "unrelated:key" in svc.active_keys
            assert [it for it in svc.outbox if it.event.key == exact_key] == []
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert news_runs == []

            await clock.advance(30)  # well inside 14400s warning cooldown
            await _step_scheduler_tick(sched, clock)
            queued = [it for it in svc.outbox if it.event.key == exact_key]
            assert len(queued) == 1
            assert queued[0].event.body == "reason=deferral_bound_exceeded deferred_s=1500.0"
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_a2b_real_alert_service_expired_preexisting_key_pruned_and_not_removed_by_helper(
    tmp_path, monkeypatch
):
    """A2b (Risk 2cdbb9a1 replacement): force an expired exact entry in active_keys with no queued
    item, then inject one-shot pre-admission raise in _make_room_for. Old state is pruned by real
    AlertService, new state installed in call is NOT removed or restored by helper (since key was
    present at helper entry without Z-4 ownership), no admission is confirmed, and no launch occurs."""
    from stock_agent.alerts import DedupState, Severity

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "a2b",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        svc = sched.alerts
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            await clock.advance(1500)
            busy[0] = False

            old_ts = clock.now_utc() - timedelta(seconds=20000)
            old_state = DedupState(
                first_seen_at=old_ts,
                last_sent_at=old_ts,
                severity=Severity.WARNING,
                suppressed_count=4,
            )
            svc.active_keys[exact_key] = old_state
            assert [it for it in svc.outbox if it.event.key == exact_key] == []

            installed_in_call: list[object] = []

            def _raise_room(sev):
                cur = svc.active_keys.get(exact_key)
                assert cur is not None and cur is not old_state  # old pruned at 486, new installed at 528
                installed_in_call.append(cur)
                raise RuntimeError("pre-admission raise")

            monkeypatch.setattr(svc, "_make_room_for", _raise_room)
            await _step_scheduler_tick(sched, clock)

            assert len(installed_in_call) == 1
            # Helper neither removed the newly installed state nor restored old_state
            assert svc.active_keys.get(exact_key) is installed_in_call[0]
            assert svc.active_keys.get(exact_key) is not old_state
            assert [it for it in svc.outbox if it.event.key == exact_key] == []
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert news_runs == []
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_a3_real_alert_service_post_enqueue_save_raise_confirms_via_outbox(
    tmp_path, monkeypatch, caplog
):
    """A3 (51b0e12c): one-shot raise from _save at alerts.py:568 after outbox.append at 566:
    exact outbox key match confirms the leg, zero re-admission on later ticks, admission count 1,
    and active_keys alone without outbox/receipt is never evidence."""
    import logging

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "a3",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        svc = sched.alerts
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            await clock.advance(1500)
            # Keep busy=True across tick 1 & tick 2 to verify zero re-admission on later ticks
            orig_save = svc._save
            fail_save = True
            alert_calls = 0
            orig_alert = svc.alert

            def _save_boom():
                nonlocal fail_save
                if fail_save:
                    fail_save = False
                    raise OSError("save boom")
                return orig_save()

            def _spy_alert(*a, **kw):
                nonlocal alert_calls
                alert_calls += 1
                return orig_alert(*a, **kw)

            monkeypatch.setattr(svc, "_save", _save_boom)
            monkeypatch.setattr(svc, "alert", _spy_alert)

            caplog.clear()
            await _step_scheduler_tick(sched, clock)
            assert alert_calls == 1
            assert len([it for it in svc.outbox if it.event.key == exact_key]) == 1
            assert exact_key not in sched._last_issue
            sched_recs = [r for r in caplog.records if r.name == "stock_agent.scheduler"]
            assert len(sched_recs) == 1
            assert (
                sched_recs[0].getMessage()
                == f"live_news deferral leg post-enqueue error: window={ep_window} leg=alert err=OSError"
            )
            assert sched_recs[0].exc_info is None
            assert sched._news_deferral.bound_published is True
            assert sched._news_deferral.bound_latched is True
            assert news_runs == []

            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert alert_calls == 1  # zero re-admission

            busy[0] = False
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert alert_calls == 1
            assert len([it for it in svc.outbox if it.event.key == exact_key]) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_a4_real_alert_service_receipt_prequeued_and_foreign_active_key(tmp_path, monkeypatch):
    """A4 (51b0e12c + Risk 2cdbb9a1):
    (i) episode receipt held -> later ticks make 0 alert calls;
    (ii) exact-key item pre-queued in outbox before first attempt -> confirmed with 0 alert calls;
    (iii) active key present with no queued item and no receipt -> alert returns False from dedup,
          0 new admissions (delta == 0), no confirmation, entry untouched by helper, no launch."""
    from stock_agent.alerts import AlertEvent, DedupState, OutboxItem, Severity

    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # (i) Receipt held -> 0 alert calls on later ticks
        c1 = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        b1 = [True]
        r1: list[datetime] = []
        s1, _ = _make_r565_scheduler(
            tmp_path / "a4_i_real", monkeypatch, c1, busy_ref=b1, news_runs=r1, real_alerts=True
        )
        try:
            cnt_i = [0]
            orig_alert_i = s1.alerts.alert
            monkeypatch.setattr(
                s1.alerts,
                "alert",
                lambda *a, **kw: (cnt_i.__setitem__(0, cnt_i[0] + 1), orig_alert_i(*a, **kw))[1],
            )
            await _step_scheduler_tick(s1, c1)
            await c1.advance(1500)
            await _step_scheduler_tick(s1, c1)
            assert cnt_i[0] == 1
            assert s1._news_deferral.bound_published is True
            await c1.advance(30)
            await _step_scheduler_tick(s1, c1)
            b1[0] = False
            await c1.advance(30)
            await _step_scheduler_tick(s1, c1)
            assert cnt_i[0] == 1
            assert len(r1) == 1
        finally:
            s1.ledger.store.close()

        # (ii) Exact-key item already queued in outbox before first attempt -> 0 alert calls
        c2 = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        b2 = [True]
        r2: list[datetime] = []
        s2, _ = _make_r565_scheduler(
            tmp_path / "a4_ii", monkeypatch, c2, busy_ref=b2, news_runs=r2, real_alerts=True
        )
        try:
            await _step_scheduler_tick(s2, c2)
            ep_win2 = s2._news_deferral.first_window
            ek2 = f"news-deferral-bound:{ep_win2}"
            s2.alerts.outbox.append(
                OutboxItem(
                    event=AlertEvent(
                        event_id="alrt-prequeued",
                        created_at=c2.now_utc(),
                        severity=Severity.WARNING,
                        title="live_news deferral bound exceeded",
                        body="reason=deferral_bound_exceeded deferred_s=1500.0",
                        key=ek2,
                    ),
                    next_attempt_at=c2.now_utc(),
                )
            )
            cnt_ii = [0]
            orig_alert_ii = s2.alerts.alert
            monkeypatch.setattr(
                s2.alerts,
                "alert",
                lambda *a, **kw: (cnt_ii.__setitem__(0, cnt_ii[0] + 1), orig_alert_ii(*a, **kw))[1],
            )
            await c2.advance(1500)
            b2[0] = False
            await _step_scheduler_tick(s2, c2)
            assert cnt_ii[0] == 0
            assert len(r2) == 1
        finally:
            s2.ledger.store.close()

        # (iii) Active key with no queued item and no receipt -> 0 new admissions (delta == 0), unconfirmed, no launch
        c3 = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        b3 = [True]
        r3: list[datetime] = []
        s3, _ = _make_r565_scheduler(
            tmp_path / "a4_iii", monkeypatch, c3, busy_ref=b3, news_runs=r3, real_alerts=True
        )
        try:
            await _step_scheduler_tick(s3, c3)
            ep_win3 = s3._news_deferral.first_window
            ek3 = f"news-deferral-bound:{ep_win3}"
            await c3.advance(1500)
            b3[0] = False

            seeded = DedupState(
                first_seen_at=c3.now_utc() - timedelta(seconds=10),
                last_sent_at=c3.now_utc() - timedelta(seconds=10),
                severity=Severity.WARNING,
                suppressed_count=2,
            )
            s3.alerts.active_keys[ek3] = seeded
            outbox_before = len([it for it in s3.alerts.outbox if it.event.key == ek3])
            j_alert_before = len(
                [r for r in s3.journal.read() if r.get("kind") == "alert" and r.get("key") == ek3]
            )

            await _step_scheduler_tick(s3, c3)
            outbox_after = len([it for it in s3.alerts.outbox if it.event.key == ek3])
            j_alert_after = len(
                [r for r in s3.journal.read() if r.get("kind") == "alert" and r.get("key") == ek3]
            )
            assert outbox_after - outbox_before == 0
            assert j_alert_after - j_alert_before == 0
            assert s3.alerts.active_keys.get(ek3) is seeded
            assert seeded.suppressed_count == 3  # incremented by real AlertService dedup
            assert s3._news_deferral.bound_published is False
            assert s3._news_deferral.bound_latched is False
            assert r3 == []
        finally:
            s3.ledger.store.close()

    asyncio.run(_run())


def test_a5_last_issue_independence_on_deferral_bound_alert(tmp_path, monkeypatch):
    """A5 (51b0e12c): with sched._last_issue[exact_key] = now pre-seeded, the bound-alert helper
    still calls alerts.alert, and after both failed and succeeded outcomes _last_issue is unchanged."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "a5",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
            max_outbox=1,
        )
        svc = sched.alerts
        try:
            assert svc.alert("critical", "cap", "cap", key="crit:cap") is True
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            await clock.advance(1500)
            busy[0] = False

            seed_now = clock.now_utc()
            other_ts = seed_now - timedelta(minutes=5)
            sched._last_issue = {exact_key: seed_now, "unrelated:issue": other_ts}
            snapshot_before = dict(sched._last_issue)

            calls = [0]
            orig_alert = svc.alert
            monkeypatch.setattr(
                svc,
                "alert",
                lambda *a, **kw: (calls.__setitem__(0, calls[0] + 1), orig_alert(*a, **kw))[1],
            )

            # Outcome 1: capacity False -> alert WAS called despite _last_issue[exact_key] == now!
            await _step_scheduler_tick(sched, clock)
            assert calls[0] == 1
            assert sched._last_issue == snapshot_before
            assert news_runs == []

            # Outcome 2: capacity freed -> alert called and succeeds; _last_issue still untouched!
            assert await svc.flush() == 1
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert calls[0] == 2
            assert sched._last_issue == snapshot_before
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_a6_alert_exception_diagnostics_never_leak_marker_title_body_or_key(
    tmp_path, monkeypatch, caplog
):
    """A6 (51b0e12c): inject an exception carrying SYNTHETIC_MARKER_A6; captured logs contain at
    most window, leg token ('alert') and exception class name, never marker, title, body, or key."""
    import logging

    marker = "SYNTHETIC" + "_MARKER_A6"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "a6", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            title = "live_news deferral bound exceeded"
            body = "reason=deferral_bound_exceeded deferred_s=1500.0"

            def _boom_alert(*a, **kw):
                raise ValueError(f"secret={marker}")

            sched.alerts = SimpleNamespace(alert=_boom_alert)
            await clock.advance(1500)
            busy[0] = False
            caplog.clear()

            await _step_scheduler_tick(sched, clock)
            assert news_runs == []
            assert sched._news_deferral.bound_published is False
            assert len(caplog.records) >= 1
            for rec in caplog.records:
                msg = rec.getMessage()
                assert marker not in msg
                assert title not in msg
                assert body not in msg
                assert exact_key not in msg
                assert rec.exc_info is None
                if rec.name == "stock_agent.scheduler":
                    assert (
                        msg
                        == f"live_news deferral leg unconfirmed: window={ep_window} leg=alert err=ValueError"
                    )
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_s1_awaitable_alert_timeout_2s_blocks_and_recalls(tmp_path, monkeypatch):
    """S1 (51b0e12c): awaitable alert that never resolves times out after 2s virtual time,
    leaves leg unconfirmed with no launch, and next tick re-calls it (call_count == 2)."""
    import threading

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "s1", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )

        async def _await_with_real_watchdog(aw, *, limit_s: float = 5.0):
            task = aw if isinstance(aw, asyncio.Task) else asyncio.create_task(aw)
            watchdog_fired = False

            def _expire() -> None:
                nonlocal watchdog_fired
                watchdog_fired = True
                loop.call_soon_threadsafe(task.cancel)

            timer = threading.Timer(limit_s, _expire)
            timer.daemon = True
            timer.start()
            try:
                result = await task
            except asyncio.CancelledError as exc:
                if watchdog_fired:
                    raise AssertionError("S1 real-time watchdog expired") from exc
                raise
            finally:
                timer.cancel()
            assert watchdog_fired is False, "S1 real-time watchdog expired"
            return result

        try:
            await _await_with_real_watchdog(_step_scheduler_tick(sched, clock))
            await clock.advance(1500)
            busy[0] = False

            entered = asyncio.Event()
            call_count = 0

            async def _hang_alert(*a, **kw):
                nonlocal call_count
                call_count += 1
                entered.set()
                await asyncio.Event().wait()
                return True

            sched.alerts = SimpleNamespace(alert=_hang_alert)

            for expected_calls in (1, 2):
                entered.clear()
                t = asyncio.create_task(_step_scheduler_tick(sched, clock))
                try:
                    await _await_with_real_watchdog(entered.wait())
                    await clock.advance(1.9)
                    for _ in range(4):
                        await asyncio.sleep(0)
                    assert not t.done()
                    await clock.advance(0.2)
                    await _await_with_real_watchdog(t)
                finally:
                    if not t.done():
                        t.cancel()
                        await asyncio.gather(t, return_exceptions=True)
                assert call_count == expected_calls
                assert sched._news_deferral.bound_published is False
                assert sched._news_deferral.bound_latched is False
                assert news_runs == []
                await clock.advance(30)
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_s1b_awaitable_alert_outer_cancel_raises_cancelled_error(tmp_path, monkeypatch):
    """S1b (51b0e12c): cancelling the scheduler tick task during awaitable alert raises
    CancelledError out of the tick, with no launch and no receipt."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "s1b", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            await clock.advance(1500)
            busy[0] = False

            entered = asyncio.Event()

            async def _non_admitting_wait(*a, **kw):
                entered.set()
                await asyncio.Event().wait()
                return False

            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"
            sched.alerts = SimpleNamespace(alert=_non_admitting_wait)
            t = asyncio.create_task(sched._tick(clock.now_et))
            await entered.wait()
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
            assert exact_key not in sched._last_issue
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert "live_news" not in sched._job_tasks
            assert news_runs == []

            # Next tick with working sink still calls alert (not suppressed by _last_issue) and launches
            retry_keys: list[str | None] = []
            sched.alerts = SimpleNamespace(
                alert=lambda *a, **kw: retry_keys.append(kw.get("key")) or True
            )
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert retry_keys == [exact_key]
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_s2_injected_sink_parametrized_returns_sync_and_async(tmp_path, monkeypatch):
    """S2 (51b0e12c): sync and awaitable sinks returning False, None, 1, 'True', object(), or
    raising an exception are each unconfirmed with no launch; awaitable resolving to literal True
    is confirmed and launches once."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "s2", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            non_true_values = [False, None, 1, "True", object()]
            for val in non_true_values:
                # Sync return + decoy outbox/active_keys that must never be introspected on non-AlertService
                sched.alerts = SimpleNamespace(
                    alert=lambda *a, v=val, **kw: v,
                    outbox=property(lambda self: (_ for _ in ()).throw(AssertionError("no outbox introspection"))),
                )
                await _step_scheduler_tick(sched, clock)
                assert sched._news_deferral.bound_published is False
                assert sched._news_deferral.bound_latched is False
                assert news_runs == []

                # Awaitable return
                async def _async_ret(*a, v=val, **kw):
                    return v

                sched.alerts = SimpleNamespace(alert=_async_ret)
                await _step_scheduler_tick(sched, clock)
                assert sched._news_deferral.bound_published is False
                assert sched._news_deferral.bound_latched is False
                assert news_runs == []

            # Sync raise & async raise
            sched.alerts = SimpleNamespace(
                alert=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("sync boom"))
            )
            await _step_scheduler_tick(sched, clock)
            assert sched._news_deferral.bound_published is False and news_runs == []

            async def _async_boom(*a, **kw):
                raise RuntimeError("async boom")

            sched.alerts = SimpleNamespace(alert=_async_boom)
            await _step_scheduler_tick(sched, clock)
            assert sched._news_deferral.bound_published is False and news_runs == []

            # Finally, awaitable resolving to literal True confirms and launches once
            admitted_keys: set[str] = set()

            async def _async_true(sev, title, body, key=None):
                assert key == f"news-deferral-bound:{ep_window}"
                assert body == "reason=deferral_bound_exceeded deferred_s=1500.0"
                admitted_keys.add(key)
                return True

            sched.alerts = SimpleNamespace(alert=_async_true)
            await _step_scheduler_tick(sched, clock)
            assert admitted_keys == {f"news-deferral-bound:{ep_window}"}
            assert len(news_runs) == 1
            assert sched._news_deferral is None
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_s3_injected_sink_without_alert_attribute_unconfirmed(tmp_path, monkeypatch):
    """S3 (51b0e12c): a sink without an alert attribute (or non-callable alert) stays unconfirmed."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "s3", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            await clock.advance(1500)
            busy[0] = False

            sched.alerts = SimpleNamespace()
            await _step_scheduler_tick(sched, clock)
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert news_runs == []

            sched.alerts = SimpleNamespace(alert=12345)
            await _step_scheduler_tick(sched, clock)
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert news_runs == []
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_s4_alerts_none_unconfirmed_bounded_diag_protection_advances(
    tmp_path, monkeypatch, caplog
):
    """S4 (51b0e12c): alerts is None -> unconfirmed, bounded diagnostic only, no launch, and
    protection ticks keep advancing."""
    import logging

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, _ = _make_r565_scheduler(
            tmp_path / "s4",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        sched.alerts = None
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False
            caplog.clear()

            for _ in range(3):
                p0 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p0 + 1
                assert sched._news_deferral.bound_published is False
                assert sched._news_deferral.bound_latched is False
                assert news_runs == []
                await clock.advance(30)

            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
            for rec in caplog.records:
                assert "live_news deferral bound exceeded" not in rec.getMessage()
                assert "deferred_s=" not in rec.getMessage()
                if rec.name == "stock_agent.scheduler":
                    assert (
                        rec.getMessage()
                        == f"live_news deferral leg unconfirmed: window={ep_window} leg=alert"
                    )
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_z6_1_real_alert_service_600s_cooldown_drained_prune_never_re_alerts(
    tmp_path, monkeypatch
):
    """Z6-1 (51b0e12c §3): real scheduler + real AlertService with ALERT_WARNING_COOLDOWN_SEC=600.
    Admit at 1500s bound, drain via local delivery double keeping active_keys entry, keep analysis
    busy past 600s cooldown including after _prune_active_keys removes the expired entry: counting
    spy shows 0 new bound alert calls and admission count stays 1."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "z6_1",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
            warning_cooldown_sec=600,
        )
        svc = sched.alerts
        try:
            bound_calls: list[str] = []
            orig_alert = svc.alert

            def _spy_alert(severity, title, body, key=None, **kw):
                if key and key.startswith("news-deferral-bound:"):
                    bound_calls.append(key)
                return orig_alert(severity, title, body, key=key, **kw)

            monkeypatch.setattr(svc, "alert", _spy_alert)

            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"

            await clock.advance(1500)
            await _step_scheduler_tick(sched, clock)
            assert bound_calls == [exact_key]
            assert sched._last_issue == {}
            assert sched._news_deferral.bound_published is True
            assert sched._news_deferral.bound_latched is True

            # Drain with enabled local delivery double, keeping active_keys[exact_key]
            assert await svc.flush() == 1
            assert svc.outbox == []
            assert exact_key in svc.active_keys

            # Advance past 600s warning cooldown while busy=True (22 ticks * 30s = 660s)
            for step_i in range(22):
                await clock.advance(30)
                if step_i == 20:
                    # Trigger _prune_active_keys at > 600s elapsed via an unrelated info alert
                    svc.alert("info", "probe", "probe", key="probe:prune")
                    assert exact_key not in svc.active_keys
                await _step_scheduler_tick(sched, clock)
                assert bound_calls == [exact_key]

            busy[0] = False
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert bound_calls == [exact_key]
            j_alerts = [
                r
                for r in sched.journal.read()
                if r.get("kind") == "alert" and r.get("key") == exact_key
            ]
            assert len(j_alerts) == 1
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_z6_2_fresh_scheduler_after_drain_derives_new_slot_window_no_old_key_call(
    tmp_path, monkeypatch
):
    """Z6-2 (51b0e12c §3): start a fresh scheduler on the same persisted alert state after drain,
    with analysis busy at a later slot: its first_window differs from the old one and is derived
    from the current slot, and no call is made with the old key (nor is _last_issue touched)."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        runs1: list[datetime] = []
        shared_dir = tmp_path / "z6_2_shared"
        sched1, _ = _make_r565_scheduler(
            shared_dir,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=runs1,
            real_alerts=True,
        )
        try:
            await _step_scheduler_tick(sched1, clock)
            old_window = sched1._news_deferral.first_window
            old_key = f"news-deferral-bound:{old_window}"
            await clock.advance(1500)
            await _step_scheduler_tick(sched1, clock)
            assert await sched1.alerts.flush() == 1
            assert old_key in sched1.alerts.active_keys
        finally:
            sched1.ledger.store.close()

        # Advance to a new 180s slot and start a fresh scheduler on the same persisted outbox
        await clock.advance(300)
        runs2: list[datetime] = []
        sched2, _ = _make_r565_scheduler(
            shared_dir,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=runs2,
            real_alerts=True,
        )
        try:
            seen_keys: list[str | None] = []
            orig_alert2 = sched2.alerts.alert
            monkeypatch.setattr(
                sched2.alerts,
                "alert",
                lambda sev, t, b, key=None, **kw: (
                    seen_keys.append(key),
                    orig_alert2(sev, t, b, key=key, **kw),
                )[1],
            )
            await _step_scheduler_tick(sched2, clock)
            new_window = sched2._news_deferral.first_window
            expected_slot = int(clock.now_et.timestamp()) // sched_mod.NEWS_SECONDS
            assert new_window == f"{clock.now_et.date().isoformat()}:{expected_slot}"
            assert new_window != old_window
            assert old_key not in seen_keys

            await clock.advance(1500)
            busy[0] = False
            await _step_scheduler_tick(sched2, clock)
            assert old_key not in seen_keys
            assert seen_keys == [f"news-deferral-bound:{new_window}"]
            assert sched2._last_issue == {}
            assert len(runs2) == 1
        finally:
            sched2.ledger.store.close()

    asyncio.run(_run())


def test_z6_3_restart_within_originating_180s_slot_below_bound_zero_admissions(
    tmp_path, monkeypatch
):
    """Z6-3 (51b0e12c §3): restart within the originating 180s slot keeps deferral below 1500s,
    admission count for that key is 0, and closed _NewsDeferral episode fields hold."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        # 10:00:00 ET = 1795868400 -> exact start of a 180s slot
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        runs1: list[datetime] = []
        shared_dir = tmp_path / "z6_3_shared"
        sched1, _ = _make_r565_scheduler(
            shared_dir, monkeypatch, clock, busy_ref=busy, news_runs=runs1, real_alerts=True
        )
        try:
            await _step_scheduler_tick(sched1, clock)
            orig_window = sched1._news_deferral.first_window
            assert hasattr(sched1._news_deferral, "persisted_deferred_s")
            assert sched1._news_deferral.persisted_deferred_s is None
        finally:
            sched1.ledger.store.close()

        # Restart 60s later (still inside same 180s slot!)
        await clock.advance(60)
        runs2: list[datetime] = []
        sched2, _ = _make_r565_scheduler(
            shared_dir, monkeypatch, clock, busy_ref=busy, news_runs=runs2, real_alerts=True
        )
        try:
            await _step_scheduler_tick(sched2, clock)
            assert sched2._news_deferral.first_window == orig_window
            assert sched2._news_deferral.persisted_deferred_s is None

            # Busy clears after 300s (< 1500s bound)
            await clock.advance(300)
            busy[0] = False
            await _step_scheduler_tick(sched2, clock)
            key = f"news-deferral-bound:{orig_window}"
            assert [it for it in sched2.alerts.outbox if it.event.key == key] == []
            assert [
                r for r in sched2.journal.read() if r.get("kind") == "alert" and r.get("key") == key
            ] == []
            assert len(runs2) == 1
        finally:
            sched2.ledger.store.close()

    asyncio.run(_run())


def _assert_no_marker_anywhere(
    markers: tuple[str, ...],
    *,
    caplog,
    journal: Journal,
    alerts_svc_or_log,
    reported_exceptions: list[tuple[str, Exception]],
) -> None:
    excluded_journal_msgs = {
        "journal: cannot read %s: %s",
        "journal: could not read %s for seq: %s",
    }
    for rec in caplog.records:
        rendered = rec.getMessage()
        if rec.name == "stock_agent.journal" and (
            rec.msg in excluded_journal_msgs
            or rendered.startswith(("journal: cannot read ", "journal: could not read "))
        ):
            continue
        for m in markers:
            assert m not in rendered
            assert m not in str(rec.args)
        assert rec.exc_info is None

    for jrec in journal.read():
        dumped = json.dumps(jrec, default=str)
        for m in markers:
            assert m not in dumped

    if hasattr(alerts_svc_or_log, "outbox"):
        for item in alerts_svc_or_log.outbox:
            ev = item.event
            blob = json.dumps(
                {
                    "title": ev.title,
                    "body": ev.body,
                    "key": ev.key,
                    "fields": ev.fields,
                    "embeds": ev.embeds,
                },
                default=str,
            )
            for m in markers:
                assert m not in blob
    elif isinstance(alerts_svc_or_log, list):
        blob = json.dumps(alerts_svc_or_log, default=str)
        for m in markers:
            assert m not in blob

    for _where, exc in reported_exceptions:
        for m in markers:
            assert m not in str(exc)
            assert m not in repr(exc.args)


def test_l1_append_outcome_and_scheduler_no_marker_leak(tmp_path, monkeypatch, caplog):
    """L1 (a0d146b9 + 94a83bc2 items 3-4): os.write raises OSError with marker path and
    _health.last_error is preset to a marker. Every stock_agent.journal record emitted by
    append_outcome has level ERROR, static literal msg, args drawn only from kind, outcome token,
    and type(e).__name__, no exc_info; health() updates sanitized last_error; zero marker leak."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    m_path = "SYNTHETIC" + "_MARKER_L1_PATH"
    m_health = "SYNTHETIC" + "_MARKER_L1_HEALTH"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "l1", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        reported: list[tuple[str, Exception]] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda where, exc, **kw: asyncio.sleep(0, result=reported.append((where, exc))),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            await clock.advance(1500)
            busy[0] = False

            sched.journal._health.last_error = m_health
            errors_before = sched.journal._health.errors
            real_write = journal_mod.os.write
            step = 0

            def _write_l1(fd: int, buf: bytes | memoryview) -> int:
                nonlocal step
                step += 1
                if step == 1:
                    raise OSError(errno.ENOSPC, f"msg-{m_path}", f"/tmp/{m_path}/j.jsonl")
                if step == 2:
                    raise OSError(errno.EIO, f"eio-{m_path}", f"/tmp/{m_path}/j.jsonl")
                return real_write(fd, buf)

            raw_journal_errors: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
            orig_j_error = journal_mod.logger.error

            def _spy_j_error(msg, *args, **kwargs):
                raw_journal_errors.append((msg, args, kwargs))
                return orig_j_error(msg, *args, **kwargs)

            monkeypatch.setattr(journal_mod.logger, "error", _spy_j_error)
            monkeypatch.setattr(journal_mod.os, "write", _write_l1)
            caplog.clear()

            # Tick 1 -> NO_BYTES
            await _step_scheduler_tick(sched, clock)
            h1 = sched.journal.health()
            assert h1.ok is False
            assert h1.errors == errors_before + 1
            assert h1.last_error == "OSError: NO_BYTES"

            # Tick 2 -> UNKNOWN
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            h2 = sched.journal.health()
            assert h2.ok is False
            assert h2.errors == errors_before + 2
            assert h2.last_error == "OSError: UNKNOWN"

            j_records = [r for r in caplog.records if r.name == "stock_agent.journal"]
            assert len(j_records) == 2
            assert len(raw_journal_errors) == 2
            allowed_tokens = {
                "decision",
                "research.news_deferral",
                "NO_BYTES",
                "UNKNOWN",
                "OSError",
            }
            for raw_msg, raw_args, raw_kw in raw_journal_errors:
                assert raw_msg == "journal append_outcome failed: kind=%s outcome=%s err=%s"
                assert set(raw_args) <= allowed_tokens
                assert not raw_kw.get("exc_info")
            assert [r.getMessage() for r in j_records] == [
                "journal append_outcome failed: kind=decision outcome=NO_BYTES err=OSError",
                "journal append_outcome failed: kind=decision outcome=UNKNOWN err=OSError",
            ]
            for rec in j_records:
                assert rec.levelno == logging.ERROR
                if rec.args:
                    assert set(rec.args) <= allowed_tokens
                assert rec.exc_info is None

            _assert_no_marker_anywhere(
                (m_path, m_health),
                caplog=caplog,
                journal=sched.journal,
                alerts_svc_or_log=alerts_log,
                reported_exceptions=reported,
            )

            # Verify ACK restores health().ok is True
            monkeypatch.setattr(journal_mod.os, "write", real_write)
            out_ok = sched.journal.append_outcome("decision", event="probe")
            assert repr(out_ok).startswith("ACK(")
            assert sched.journal.health().ok is True
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_l2_make_room_and_save_marker_exceptions_never_leak(tmp_path, monkeypatch, caplog):
    """L2 (a0d146b9): one-shot raises from _make_room_for and from _save on real AlertService,
    each carrying a synthetic marker, never leak into logs, journal, alerts, or exceptions."""
    import logging

    m_room = "SYNTHETIC" + "_MARKER_L2_ROOM"
    m_save = "SYNTHETIC" + "_MARKER_L2_SAVE"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "l2",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        svc = sched.alerts
        reported: list[tuple[str, Exception]] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda where, exc, **kw: asyncio.sleep(0, result=reported.append((where, exc))),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            await clock.advance(1500)
            busy[0] = False

            orig_room = svc._make_room_for
            orig_save = svc._save
            room_once = True
            save_once = True

            def _room_raise(sev):
                nonlocal room_once
                if room_once:
                    room_once = False
                    raise RuntimeError(f"room={m_room}")
                return orig_room(sev)

            def _save_raise():
                nonlocal save_once
                if save_once:
                    save_once = False
                    raise OSError(f"save={m_save}")
                return orig_save()

            monkeypatch.setattr(svc, "_make_room_for", _room_raise)
            monkeypatch.setattr(svc, "_save", _save_raise)
            caplog.clear()

            await _step_scheduler_tick(sched, clock)
            assert news_runs == []
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            assert len(news_runs) == 1

            _assert_no_marker_anywhere(
                (m_room, m_save),
                caplog=caplog,
                journal=sched.journal,
                alerts_svc_or_log=svc,
                reported_exceptions=reported,
            )
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_l3_alert_event_exact_title_body_key_and_empty_fields_embeds(tmp_path, monkeypatch):
    """L3 (a0d146b9): exact equality of AlertEvent title, body (deferred_s == persisted), and key
    with literals; fields and embeds empty; _last_issue untouched."""
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "l3",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        svc = sched.alerts
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1512.5)
            busy[0] = False
            await _step_scheduler_tick(sched, clock)

            assert sched._last_issue == {}
            assert len(svc.outbox) == 1
            ev = svc.outbox[0].event
            assert ev.title == "live_news deferral bound exceeded"
            assert ev.body == "reason=deferral_bound_exceeded deferred_s=1512.5"
            assert ev.key == f"news-deferral-bound:{ep_window}"
            assert ev.fields == []
            assert ev.embeds == []
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    asyncio.run(_run())


def test_l4_prequeued_other_key_outbox_item_untouched_and_uninspected(
    tmp_path, monkeypatch, caplog
):
    """L4 (a0d146b9): a pre-queued other-key OutboxItem whose body and fields carry a marker
    during A3 and A4 runs is unchanged (same object, same position 0), never read for body/fields
    by the bound helper, and its marker never leaks."""
    import logging
    from stock_agent.alerts import AlertEvent, OutboxItem, Severity

    marker = "SYNTHETIC" + "_MARKER_L4"

    class _GuardedEvent(AlertEvent):
        def __getattribute__(self, name: str):
            if name in ("body", "fields", "embeds", "title") and getattr(
                _GuardedEvent, "_trap_active", False
            ):
                raise AssertionError(f"helper must not read foreign outbox event.{name}")
            return super().__getattribute__(name)

    async def _run_subcase(mode: str) -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / f"l4_{mode}",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        svc = sched.alerts
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            exact_key = f"news-deferral-bound:{ep_window}"

            foreign_item = OutboxItem(
                event=_GuardedEvent(
                    event_id="alrt-foreign-0",
                    created_at=clock.now_utc(),
                    severity=Severity.WARNING,
                    title=f"foreign-{marker}",
                    body=f"body-{marker}",
                    key="foreign:key",
                    fields=[("k", marker, False)],
                ),
                next_attempt_at=clock.now_utc(),
            )
            svc.outbox.append(foreign_item)

            if mode == "a4_prequeued":
                svc.outbox.append(
                    OutboxItem(
                        event=AlertEvent(
                            event_id="alrt-own-1",
                            created_at=clock.now_utc(),
                            severity=Severity.WARNING,
                            title="live_news deferral bound exceeded",
                            body="reason=deferral_bound_exceeded deferred_s=1500.0",
                            key=exact_key,
                        ),
                        next_attempt_at=clock.now_utc(),
                    )
                )
                _GuardedEvent._trap_active = True
            else:
                # A3 mode: _save raises once after enqueue (before _save serializes outbox!)
                monkeypatch.setattr(
                    svc,
                    "_save",
                    lambda: (_ for _ in ()).throw(OSError("a3 save raise")),
                )
                _GuardedEvent._trap_active = True

            await clock.advance(1500)
            busy[0] = False
            caplog.clear()
            try:
                await _step_scheduler_tick(sched, clock)
            finally:
                _GuardedEvent._trap_active = False

            assert svc.outbox[0] is foreign_item
            assert len([it for it in svc.outbox if it.event.key == exact_key]) == 1
            assert exact_key not in sched._last_issue
            assert len(news_runs) == 1
            for rec in caplog.records:
                assert marker not in rec.getMessage()
            for jrec in sched.journal.read():
                assert marker not in json.dumps(jrec, default=str)
        finally:
            _GuardedEvent._trap_active = False
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run_subcase("a4_prequeued"))
        asyncio.run(_run_subcase("a3_save_raise"))


def test_l5_news_deferral_closed_fields_and_append_outcome_repr_contract(
    tmp_path, monkeypatch, caplog
):
    """L5 (a0d146b9 + 94a83bc2 item 5):
    - dataclasses.fields(_NewsDeferral) names equal the closed Z-1 set;
    - per-leg state is bool, int | None, or Enum over {PENDING, NO_BYTES, UNKNOWN, CONFIRMED};
    - JournalAppendOutcome repr contains only class and seq, and seq is int iff ACK;
    - after NO_BYTES, UNKNOWN, and A3 states, no field value on _NewsDeferral is a
      JournalAppendOutcome, Exception, dict, OutboxItem, AlertEvent, or Path, and marker never leaks."""
    import dataclasses
    import errno
    import logging
    from enum import Enum
    import stock_agent.journal as journal_mod
    from stock_agent.alerts import AlertEvent, OutboxItem

    expected_fields = {
        "day_key",
        "first_window",
        "started_mono",
        "started_at",
        "persisted_deferred_s",
        "decision_state",
        "decision_seq",
        "decision_warned",
        "deferral_state",
        "deferral_seq",
        "deferral_warned",
        "bound_published",
        "bound_latched",
    }
    actual_fields = {f.name for f in dataclasses.fields(sched_mod._NewsDeferral)}
    assert actual_fields == expected_fields

    JournalAppendStatus = getattr(journal_mod, "JournalAppendStatus")
    JournalAppendOutcome = getattr(journal_mod, "JournalAppendOutcome")
    assert repr(JournalAppendOutcome(JournalAppendStatus.ACK, 7)) == "ACK(7)"
    assert repr(JournalAppendOutcome(JournalAppendStatus.NO_BYTES, None)) == "NO_BYTES"
    assert repr(JournalAppendOutcome(JournalAppendStatus.UNKNOWN, None)) == "UNKNOWN"
    with pytest.raises(ValueError):
        JournalAppendOutcome(JournalAppendStatus.ACK, None)
    with pytest.raises(ValueError):
        JournalAppendOutcome(JournalAppendStatus.ACK, True)
    with pytest.raises(ValueError):
        JournalAppendOutcome(JournalAppendStatus.NO_BYTES, 1)
    with pytest.raises(ValueError):
        JournalAppendOutcome(JournalAppendStatus.UNKNOWN, 1)

    def _check_ep_values(ep) -> None:
        assert ep is not None
        base_four = {"day_key", "first_window", "started_mono", "started_at"}
        for f in dataclasses.fields(ep):
            val = getattr(ep, f.name)
            assert not isinstance(
                val,
                (JournalAppendOutcome, BaseException, dict, OutboxItem, AlertEvent, Path),
            )
            if f.name in base_four:
                continue
            if f.name == "persisted_deferred_s":
                assert val is None or (isinstance(val, float) and not isinstance(val, bool))
            elif isinstance(val, Enum):
                assert {m.name for m in type(val)} == {
                    "PENDING",
                    "NO_BYTES",
                    "UNKNOWN",
                    "CONFIRMED",
                }
            else:
                assert isinstance(val, bool) or val is None or isinstance(val, int)

    marker = "SYNTHETIC" + "_MARKER_L5"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "l5",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        reported: list[tuple[str, Exception]] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda where, exc, **kw: asyncio.sleep(0, result=reported.append((where, exc))),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            _check_ep_values(sched._news_deferral)
            await clock.advance(1500)

            real_write = journal_mod.os.write
            step = 0

            def _fault_l5(fd: int, buf: bytes | memoryview) -> int:
                nonlocal step
                step += 1
                if step == 1:
                    raise OSError(errno.ENOSPC, marker)
                if step == 3:
                    raise OSError(errno.EIO, marker)
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "write", _fault_l5)
            caplog.clear()

            # Step 1: NO_BYTES on decision
            await _step_scheduler_tick(sched, clock)
            _check_ep_values(sched._news_deferral)

            # Step 2 (decision ACK) + Step 3 (UNKNOWN on research.news_deferral)
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)
            _check_ep_values(sched._news_deferral)

            _assert_no_marker_anywhere(
                (marker,),
                caplog=caplog,
                journal=sched.journal,
                alerts_svc_or_log=sched.alerts,
                reported_exceptions=reported,
            )

            # Separate A3 episode check while busy=True so ep stays alive after bound_latched
            c_a3 = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
            s_a3, _ = _make_r565_scheduler(
                tmp_path / "l5_a3",
                monkeypatch,
                c_a3,
                busy_ref=[True],
                news_runs=[],
                real_alerts=True,
            )
            try:
                monkeypatch.setattr(journal_mod.os, "write", real_write)
                await _step_scheduler_tick(s_a3, c_a3)
                await c_a3.advance(1500)
                monkeypatch.setattr(
                    s_a3.alerts,
                    "_save",
                    lambda: (_ for _ in ()).throw(OSError(marker)),
                )
                await _step_scheduler_tick(s_a3, c_a3)
                _check_ep_values(s_a3._news_deferral)
            finally:
                s_a3.ledger.store.close()
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_l6_malformed_detail_json_marker_never_echoed_or_interpolated_in_sql(
    tmp_path, monkeypatch, caplog
):
    """L6 (a0d146b9): malformed job_runs.detail_json rows (BLOB, 1e999, duplicate keys, malformed
    JSON) carrying SYNTHETIC_MARKER_L6 are repaired without echoing the marker anywhere, and
    sqlite3 set_trace_callback proves zero executed SQL text contains the marker (parameterized ?)."""
    import logging

    marker = "SYNTHETIC" + "_MARKER_L6"
    sql_traces: list[str] = []
    real_connect = sqlite3.connect

    class _TracingConn(sqlite3.Connection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.set_trace_callback(sql_traces.append)

    def _traced_connect(target, *a, **kw):
        kw.setdefault("factory", _TracingConn)
        return real_connect(target, *a, **kw)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "l6", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        reported: list[tuple[str, Exception]] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda where, exc, **kw: asyncio.sleep(0, result=reported.append((where, exc))),
        )
        db_file = sched.ledger.store.path
        stamp = clock.now_utc().isoformat()
        try:
            rows = [
                (f"w_blob_{marker}", sqlite3.Binary(f'{{"reason":"deferral_bound_exceeded","deferred_s":1500.0,"m":"{marker}"}}'.encode())),
                ("w_1e999", f'{{"reason":"deferral_bound_exceeded","deferred_s":1e999,"m":"{marker}"}}'),
                ("w_dupr", f'{{"reason":"deferral_bound_exceeded","reason":"{marker}","deferred_s":1500.0}}'),
                ("w_badjson", f"{{malformed-{marker}"),
            ]
            with real_connect(db_file) as seed_conn:
                for idx, (_lbl, payload) in enumerate(rows):
                    seed_conn.execute(
                        "INSERT INTO job_runs(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                        "VALUES ('live_news_deferral', ?, 'failed', 1, ?, ?, NULL, ?)",
                        (f"l6_win_{idx}", stamp, stamp, payload),
                    )
                seed_conn.commit()

            sql_traces.clear()
            caplog.clear()
            monkeypatch.setattr(rs_mod.sqlite3, "connect", _traced_connect)
            for idx in range(len(rows)):
                assert rs_mod.record_news_deferral_bound(
                    sched.ledger.store, f"l6_win_{idx}", now=clock.now_utc(), deferred_s=1500.0
                ) == (True, True)

            assert len(sql_traces) > 0
            for stmt in sql_traces:
                assert marker not in stmt
            _assert_no_marker_anywhere(
                (marker,),
                caplog=caplog,
                journal=sched.journal,
                alerts_svc_or_log=alerts_log,
                reported_exceptions=reported,
            )
        finally:
            monkeypatch.setattr(rs_mod.sqlite3, "connect", real_connect)
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_l7_unrelated_and_extra_top_key_journal_markers_never_copied_or_logged(
    tmp_path, monkeypatch, caplog
):
    """L7 (a0d146b9): journal records of an unrelated kind and matching-kind records with an extra
    top-level key carrying synthetic markers never leak into logs, newly written journal records,
    alerts, or exceptions, while confirmation still follows J0/J1."""
    import logging

    m_unrel = "SYNTHETIC" + "_MARKER_L7_UNREL"
    m_top = "SYNTHETIC" + "_MARKER_L7_TOP"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            tmp_path / "l7",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        reported: list[tuple[str, Exception]] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda where, exc, **kw: asyncio.sleep(0, result=reported.append((where, exc))),
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            # Seed unrelated kind with marker + matching decision leg with extra top-level marker
            sched.journal.append("unrelated.kind", secret=m_unrel)
            sched.journal.append(
                "decision",
                event="job_finished",
                job="live_news_deferral",
                window_key=ep_window,
                status="failed",
                intent_ids=[],
                detail={"reason": "deferral_bound_exceeded", "deferred_s": 1500.0},
                extra_top_marker=m_top,
            )
            seq_before = sched.journal._seq or 0
            caplog.clear()

            await _step_scheduler_tick(sched, clock)
            # decision leg confirmed via J0/L7 (ignoring extra_top_marker), research leg written fresh once
            new_records = [r for r in sched.journal.read() if r.get("seq", 0) > seq_before]
            assert any(r.get("kind") == "research.news_deferral" for r in new_records)
            assert not any(
                r.get("kind") == "decision" and r.get("job") == "live_news_deferral"
                for r in new_records
            )
            for r in new_records:
                dumped = json.dumps(r, default=str)
                assert m_unrel not in dumped
                assert m_top not in dumped

            for rec in caplog.records:
                assert m_unrel not in rec.getMessage()
                assert m_top not in rec.getMessage()
            for item in sched.alerts.outbox:
                blob = json.dumps(item.to_dict(), default=str)
                assert m_unrel not in blob
                assert m_top not in blob
            assert reported == []
            assert len(news_runs) == 1
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


class _RawRecordCaptureHandler:
    """Attaches a lightweight logging.Handler directly to a named logger so LogRecord.args
    is captured before any root-logger RedactingFilter formats msg and clears args."""

    def __init__(self, logger_name: str, min_level: int = 0) -> None:
        import logging

        self._logger = logging.getLogger(logger_name)
        self._old_level = self._logger.level
        self.records: list[tuple[int, str, tuple[object, ...], object, str]] = []

        class _H(logging.Handler):
            def __init__(h_self, sink: list[tuple[int, str, tuple[object, ...], object, str]]):
                super().__init__(level=min_level)
                h_self._sink = sink

            def emit(h_self, record: logging.LogRecord) -> None:
                raw_args = tuple(record.args) if isinstance(record.args, tuple) else (record.args,)
                h_self._sink.append(
                    (
                        record.levelno,
                        str(record.msg),
                        raw_args,
                        record.exc_info,
                        record.getMessage(),
                    )
                )

        self._handler = _H(self.records)

    def __enter__(self) -> _RawRecordCaptureHandler:
        import logging

        if self._logger.level == logging.NOTSET or self._logger.level > logging.DEBUG:
            self._logger.setLevel(logging.DEBUG)
        self._logger.addHandler(self._handler)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._logger.removeHandler(self._handler)
        self._logger.setLevel(self._old_level)

    def clear(self) -> None:
        self.records.clear()


def test_g1_research_leg_unknown_variants_z7_c_z7_d_and_r7_1(tmp_path, monkeypatch, caplog):
    """G-1 (c5759f45 lines 14-23): Z7-c, Z7-d, and R7-1 (6-tick unreadable + tick-3 recovery)
    with research.news_deferral as the UNKNOWN leg and decision leg ACK on the same tick.
    Asserts record.args == (ep_window, 'research.news_deferral'), strictly one decision record
    on disk, zero retries, zero premature admission/launch, and protection advancing every tick."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    async def _run_z7_research_case(mode: str) -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / f"g1_{mode}",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        report_exc: list[object] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda *a, **kw: asyncio.sleep(0, result=report_exc.append(a)),
        )
        with _RawRecordCaptureHandler("stock_agent.scheduler", logging.WARNING) as raw_sched:
            try:
                await _step_scheduler_tick(sched, clock)
                ep_window = sched._news_deferral.first_window
                await clock.advance(1500)
                busy[0] = False

                real_write = journal_mod.os.write
                fault_step = 0
                ao_calls: list[tuple[str, str]] = []
                orig_ao = sched.journal.append_outcome

                def _fault_research_write(fd: int, buf: bytes | memoryview) -> int:
                    nonlocal fault_step
                    raw = bytes(buf)
                    if mode == "z7_c":
                        if fault_step == 0 and b'"status":"bound_exceeded"' in raw:
                            fault_step = 1
                            return real_write(fd, raw[:14])
                        if fault_step == 1:
                            fault_step = 2
                            raise OSError(errno.ENOSPC, "research torn enospc")
                    elif mode == "z7_d":
                        if fault_step == 0 and b'"status":"bound_exceeded"' in raw:
                            fault_step = 1
                            raise OSError(errno.EIO, "research first write eio")
                    return real_write(fd, buf)

                monkeypatch.setattr(journal_mod.os, "write", _fault_research_write)
                monkeypatch.setattr(
                    sched.journal,
                    "append_outcome",
                    lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
                )

                caplog.clear()
                raw_sched.clear()
                for _ in range(6):
                    p0 = prot[0]
                    await _step_scheduler_tick(sched, clock)
                    assert prot[0] == p0 + 1
                    assert sched._news_deferral.bound_latched is False
                    await clock.advance(30)

                assert len(ao_calls) == 2
                assert ao_calls[0][0] == "decision" and ao_calls[0][1].startswith("ACK(")
                assert ao_calls[1] == ("research.news_deferral", "UNKNOWN")
                assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 0)
                dec_disk = [
                    r
                    for r in sched.journal.read(kinds={"decision"})
                    if r.get("job") == "live_news_deferral"
                ]
                assert len(dec_disk) == 1
                assert alerts_log == [] and news_runs == [] and report_exc == []

                assert len(raw_sched.records) == 1
                lvl, msg, args, exc_info, formatted = raw_sched.records[0]
                assert lvl == logging.WARNING
                assert args == (ep_window, "research.news_deferral")
                assert exc_info is None
                assert (
                    formatted
                    == f"live_news blocked: deferral journal leg unconfirmed: window={ep_window} leg=research.news_deferral"
                )
                sched_warns = [
                    r
                    for r in caplog.records
                    if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
                ]
                assert len(sched_warns) == 1
                if sched_warns[0].args:
                    assert sched_warns[0].args == (ep_window, "research.news_deferral")
                assert sched_warns[0].getMessage() == formatted
            finally:
                monkeypatch.setattr(journal_mod.os, "write", real_write)
                sched.ledger.store.close()

    async def _run_r7_1_research_case(case_name: str, *, restore_at_tick: int | None) -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / case_name,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        report_exc: list[object] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda *a, **kw: asyncio.sleep(0, result=report_exc.append(a)),
        )
        with _RawRecordCaptureHandler("stock_agent.scheduler", logging.WARNING) as raw_sched:
            try:
                await _step_scheduler_tick(sched, clock)
                ep_window = sched._news_deferral.first_window
                await clock.advance(1500)
                busy[0] = False

                real_write = journal_mod.os.write
                real_close = journal_mod.os.close
                saw_bound_write = False
                fail_research_close = True
                unreadable = False
                ao_calls: list[tuple[str, str]] = []
                orig_ao = sched.journal.append_outcome

                def _spy_write(fd: int, buf: bytes | memoryview) -> int:
                    nonlocal saw_bound_write
                    if b'"status":"bound_exceeded"' in bytes(buf):
                        saw_bound_write = True
                    return real_write(fd, buf)

                def _close_fail_research(fd: int) -> None:
                    nonlocal fail_research_close, unreadable
                    real_close(fd)
                    if saw_bound_write and fail_research_close:
                        fail_research_close = False
                        unreadable = True
                        raise OSError(errno.EIO, "research close fail")

                def _unreadable_open(file, *a, **kw):
                    if unreadable and str(sched.journal.directory) in str(file):
                        raise OSError(errno.EIO, "unreadable journal")
                    return open(file, *a, **kw)

                monkeypatch.setattr(journal_mod.os, "write", _spy_write)
                monkeypatch.setattr(journal_mod.os, "close", _close_fail_research)
                monkeypatch.setattr(journal_mod, "open", _unreadable_open, raising=False)
                monkeypatch.setattr(
                    sched.journal,
                    "append_outcome",
                    lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
                )

                caplog.clear()
                raw_sched.clear()
                total_ticks = 6 if restore_at_tick is None else 3
                for tick_idx in range(1, total_ticks + 1):
                    if restore_at_tick is not None and tick_idx == restore_at_tick:
                        unreadable = False
                    p0 = prot[0]
                    await _step_scheduler_tick(sched, clock)
                    assert prot[0] == p0 + 1
                    if restore_at_tick is None or tick_idx < restore_at_tick:
                        assert len(ao_calls) == 2
                        assert ao_calls[0][0] == "decision" and ao_calls[0][1].startswith("ACK(")
                        assert ao_calls[1] == ("research.news_deferral", "UNKNOWN")
                        assert sched._news_deferral.bound_latched is False
                        assert alerts_log == []
                        assert news_runs == []
                        assert report_exc == []
                    await clock.advance(30)

                assert len(raw_sched.records) == 1
                lvl, _msg, args, exc_info, formatted = raw_sched.records[0]
                assert lvl == logging.WARNING
                assert args == (ep_window, "research.news_deferral")
                assert exc_info is None
                assert (
                    formatted
                    == f"live_news blocked: deferral journal leg unconfirmed: window={ep_window} leg=research.news_deferral"
                )
                sched_warns = [
                    r
                    for r in caplog.records
                    if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
                ]
                assert len(sched_warns) == 1
                if sched_warns[0].args:
                    assert sched_warns[0].args == (ep_window, "research.news_deferral")

                unreadable = False
                dec_disk = [
                    r
                    for r in sched.journal.read(kinds={"decision"})
                    if r.get("job") == "live_news_deferral"
                ]
                assert len(dec_disk) == 1
                assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
                if restore_at_tick is not None:
                    assert len(ao_calls) == 2
                    assert len([a for a in alerts_log if a[3] == f"news-deferral-bound:{ep_window}"]) == 1
                    assert len(news_runs) == 1
            finally:
                monkeypatch.setattr(journal_mod.os, "write", real_write)
                monkeypatch.setattr(journal_mod.os, "close", real_close)
                monkeypatch.delattr(journal_mod, "open", raising=False)
                sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run_z7_research_case("z7_c"))
        asyncio.run(_run_z7_research_case("z7_d"))
        asyncio.run(_run_r7_1_research_case("g1_r7_1_six_ticks", restore_at_tick=None))
        asyncio.run(_run_r7_1_research_case("g1_r7_1_recover_tick3", restore_at_tick=3))


def _make_real_market_calendar_for_j8(case_dir: Path, clock: FakeLoopClock):
    from stock_agent.market_calendar import MarketCalendar

    async def _get_clock():
        day = clock.now_et.date()
        closes_at = datetime(day.year, day.month, day.day, 16, 0, tzinfo=ET)
        next_day = day + timedelta(days=3 if day.weekday() == 4 else 1)
        next_open = datetime(next_day.year, next_day.month, next_day.day, 9, 30, tzinfo=ET)
        is_open_now = (
            datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
            <= clock.now_et
            < closes_at
        )
        return SimpleNamespace(
            is_open=is_open_now,
            timestamp=clock.now_et,
            next_open=next_open,
            next_close=closes_at,
        )

    async def _get_calendar(start, end):
        days = []
        cur = start
        while cur <= end:
            if cur.weekday() < 5:
                days.append(SimpleNamespace(date=cur, open="09:30", close="16:00"))
            cur += timedelta(days=1)
        return days

    return MarketCalendar(
        SimpleNamespace(get_clock=_get_clock, get_calendar=_get_calendar),
        case_dir / "market_cal_cache.json",
        now=clock.now_utc,
    )


async def _run_aged_real_cal_tick(
    sched,
    real_cal,
    clock: FakeLoopClock,
    monkeypatch,
    *,
    age_s: float = 90.0,
) -> list[tuple[MarketSource, MarketStatus, float | None, bool]]:
    orig_refresh = real_cal.refresh
    aged_once = False

    async def _aged_refresh(*a, **kw):
        nonlocal aged_once
        st = await orig_refresh(*a, **kw)
        assert st.source is MarketSource.LIVE
        assert st.status is MarketStatus.OPEN
        if not aged_once and age_s > 0.0:
            aged_once = True
            clock.mono_offset += age_s
            clock.now_et = clock.now_et + timedelta(seconds=age_s)
        return st

    gate_obs: list[tuple[MarketSource, MarketStatus, float | None, bool]] = []
    orig_gate = sched._is_market_open

    def _spy_gate(now_arg: datetime) -> bool:
        res = orig_gate(now_arg)
        st = real_cal.state
        obs_age = (
            (now_arg - st.observed_at).total_seconds()
            if st.observed_at is not None
            else None
        )
        gate_obs.append((st.source, st.status, obs_age, res))
        return res

    with monkeypatch.context() as mp:
        mp.setattr(real_cal, "refresh", _aged_refresh)
        mp.setattr(sched, "_is_market_open", _spy_gate)
        await _step_scheduler_tick(sched, clock)
    return gate_obs


def test_j8_1_same_day_non_open_preserves_episode_real_stale_calendar_recovery_declined_schedule_and_rollover(
    tmp_path, monkeypatch, caplog
):
    """J8-1 (ae57ac7b line 8; Risk 12c2a881 lines 5-6; Test 1a4ef9aa line 41 + 4866a046):
    (a) Decision leg UNKNOWN with real unpatched MarketCalendar.is_open made false via stale live
        observed_at (>60s) in an open ET session then restored in the same session, and research
        leg UNKNOWN (decision ACK) with _is_market_open false for one tick: episode unchanged
        immediately after transient tick and across 6 recovered ticks; zero reconcile/admission/launch
        on transient tick; protection advances every tick.
    (b) Z7-b close-failure UNKNOWN leg -> transient stale MarketCalendar tick (zero reconcile) ->
        recovered tick confirms UNKNOWN leg by positive exact read-back with no second append of
        that leg, appends pending research leg once, then one alert admission and one schedule
        that clears the episode.
    (c) Bound gate satisfied, real _schedule_job('live_news', ...) declines because 'live_news' is
        already in _job_tasks -> episode and receipts remain with no new launch; removing the
        obstruction clears the episode on one successful schedule with zero further journal appends
        or second admission.
    (d) Z8-R rerun with one transient false tick on day 1 before real rollover keeps day-1 episode
        and all existing Z8-R rollover assertions."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    async def _run_a(unknown_leg: str, *, use_real_stale_calendar: bool) -> None:
        case_dir = tmp_path / f"j8_1a_{unknown_leg}"
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            case_dir,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        real_cal = None
        if use_real_stale_calendar:
            real_cal = _make_real_market_calendar_for_j8(case_dir, clock)
            await real_cal.refresh()
            assert real_cal.is_open(clock.now_et) is True
            sched.calendar = real_cal

        real_write = journal_mod.os.write
        with _RawRecordCaptureHandler("stock_agent.scheduler", logging.WARNING) as raw_sched:
            try:
                await _step_scheduler_tick(sched, clock)
                ep_window = sched._news_deferral.first_window
                await clock.advance(1500)
                if real_cal is not None:
                    await real_cal.refresh()
                    assert real_cal.is_open(clock.now_et) is True
                busy[0] = False

                faulted = False
                ao_calls: list[tuple[str, str]] = []
                read_calls: list[set[str] | None] = []
                orig_ao = sched.journal.append_outcome
                orig_read = sched.journal.read

                def _eio_target(fd: int, buf: bytes | memoryview) -> int:
                    nonlocal faulted
                    raw = bytes(buf)
                    if not faulted:
                        if unknown_leg == "decision" and b'"kind":"decision"' in raw:
                            faulted = True
                            raise OSError(errno.EIO, "j8_1a decision eio")
                        if (
                            unknown_leg == "research.news_deferral"
                            and b'"status":"bound_exceeded"' in raw
                        ):
                            faulted = True
                            raise OSError(errno.EIO, "j8_1a research eio")
                    return real_write(fd, buf)

                def _spy_read(kinds=None, since=None):
                    read_calls.append(set(kinds) if kinds is not None else None)
                    return orig_read(kinds=kinds, since=since)

                monkeypatch.setattr(journal_mod.os, "write", _eio_target)
                monkeypatch.setattr(
                    sched.journal,
                    "append_outcome",
                    lambda kind, /, **kw: (r := orig_ao(kind, **kw), ao_calls.append((kind, repr(r))))[0],
                )
                monkeypatch.setattr(sched.journal, "read", _spy_read)

                caplog.clear()
                raw_sched.clear()

                # Tick 1 (open): sets target leg UNKNOWN
                p0 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p0 + 1
                ep_ref = sched._news_deferral
                assert ep_ref is not None
                ep_snap = replace(ep_ref)
                assert ep_ref.first_window == ep_window
                assert ep_ref.persisted_deferred_s == 1500.0
                if unknown_leg == "decision":
                    assert ep_ref.decision_state is sched_mod._DeferralLegState.UNKNOWN
                else:
                    assert ep_ref.decision_state is sched_mod._DeferralLegState.CONFIRMED
                    assert ep_ref.deferral_state is sched_mod._DeferralLegState.UNKNOWN

                ao_after_t1 = list(ao_calls)
                reads_before_transient = len(read_calls)

                # Transient same-day non-authorizing tick
                if use_real_stale_calendar:
                    # Real refresh succeeds with fresh LIVE/OPEN, then virtual clock ages 90s before
                    # scheduler re-reads _now_et() -> every in-tick gate observes stale LIVE (>60s) -> False
                    await clock.advance(90)
                    assert real_cal.state.source is MarketSource.LIVE
                    assert real_cal.is_open(clock.now_et) is False
                    p_tr = prot[0]
                    gate_obs_a = await _run_aged_real_cal_tick(
                        sched, real_cal, clock, monkeypatch, age_s=90.0
                    )
                    assert prot[0] == p_tr + 1
                    assert len(gate_obs_a) >= 1
                    for src, st, obs_age, res in gate_obs_a:
                        assert src is MarketSource.LIVE
                        assert st is MarketStatus.OPEN
                        assert obs_age is not None and obs_age > 60.0
                        assert res is False
                    assert real_cal.is_open(clock.now_et) is False
                else:
                    await clock.advance(30)
                    orig_is_open = sched._is_market_open
                    monkeypatch.setattr(sched, "_is_market_open", lambda now_et: False)
                    p_tr = prot[0]
                    await _step_scheduler_tick(sched, clock)
                    assert prot[0] == p_tr + 1
                    monkeypatch.setattr(sched, "_is_market_open", orig_is_open)

                # Immediately after transient tick: unchanged object + whole value, no reconcile/admit/launch
                assert sched._news_deferral is ep_ref
                assert sched._news_deferral == ep_snap
                assert len(read_calls) == reads_before_transient
                assert ao_calls == ao_after_t1
                assert alerts_log == []
                assert news_runs == []

                # Restore fresh live evidence in the same ET session and run 6 recovered open ticks
                for _ in range(6):
                    await clock.advance(30)
                    p_rec = prot[0]
                    if real_cal is not None:
                        await real_cal.refresh()
                        assert real_cal.is_open(clock.now_et) is True
                        rec_obs_a = await _run_aged_real_cal_tick(
                            sched, real_cal, clock, monkeypatch, age_s=0.0
                        )
                        assert len(rec_obs_a) >= 1
                        assert all(
                            src is MarketSource.LIVE and st is MarketStatus.OPEN and res is True
                            for src, st, _age, res in rec_obs_a
                        )
                    else:
                        await _step_scheduler_tick(sched, clock)
                    assert prot[0] == p_rec + 1
                    assert sched._news_deferral is ep_ref
                    assert sched._news_deferral == ep_snap

                assert [c for c in ao_calls[len(ao_after_t1) :] if c[0] == unknown_leg] == []
                assert ao_calls == ao_after_t1
                assert alerts_log == []
                assert news_runs == []
                assert len(raw_sched.records) == 1
                assert raw_sched.records[0][2] == (ep_window, unknown_leg)
            finally:
                monkeypatch.setattr(journal_mod.os, "write", real_write)
                sched.ledger.store.close()

    async def _run_b() -> None:
        case_dir = tmp_path / "j8_1b"
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        events_order: list[str] = []
        sched, _ = _make_r565_scheduler(
            case_dir, monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        real_cal = _make_real_market_calendar_for_j8(case_dir, clock)
        await real_cal.refresh()
        sched.calendar = real_cal

        def _alert_sink(sev, title, body, key=None):
            events_order.append(f"alert:{key}")
            return True

        sched.alerts = SimpleNamespace(alert=_alert_sink)
        real_close = journal_mod.os.close
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            await real_cal.refresh()
            busy[0] = False

            fail_close_once = True
            ao_calls: list[str] = []
            read_calls: list[set[str] | None] = []
            orig_ao = sched.journal.append_outcome
            orig_read = sched.journal.read

            def _close_fail_once(fd: int) -> None:
                nonlocal fail_close_once
                real_close(fd)
                if fail_close_once:
                    fail_close_once = False
                    raise OSError(errno.EIO, "j8_1b close fail")

            def _spy_ao(kind, /, **kw):
                events_order.append(f"ao:{kind}")
                ao_calls.append(kind)
                return orig_ao(kind, **kw)

            def _spy_read(kinds=None, since=None):
                tag = sorted(kinds)[0] if kinds else "all"
                events_order.append(f"read:{tag}")
                read_calls.append(set(kinds) if kinds is not None else None)
                return orig_read(kinds=kinds, since=since)

            monkeypatch.setattr(journal_mod.os, "close", _close_fail_once)
            monkeypatch.setattr(sched.journal, "append_outcome", _spy_ao)
            monkeypatch.setattr(sched.journal, "read", _spy_read)

            # Tick 1: complete decision line written, close fails -> decision UNKNOWN
            await _step_scheduler_tick(sched, clock)
            ep_ref = sched._news_deferral
            assert ep_ref is not None
            assert ep_ref.decision_state is sched_mod._DeferralLegState.UNKNOWN
            assert ep_ref.deferral_state is sched_mod._DeferralLegState.PENDING
            ep_snap = replace(ep_ref)
            assert ao_calls == ["decision"]
            assert news_runs == []

            # Transient stale LIVE tick: NO reconcile, NO admission, NO launch, episode unchanged
            events_order.clear()
            await clock.advance(90)
            assert real_cal.is_open(clock.now_et) is False
            gate_obs_b = await _run_aged_real_cal_tick(
                sched, real_cal, clock, monkeypatch, age_s=90.0
            )
            assert len(gate_obs_b) >= 1
            for src, st, obs_age, res in gate_obs_b:
                assert src is MarketSource.LIVE
                assert st is MarketStatus.OPEN
                assert obs_age is not None and obs_age > 60.0
                assert res is False
            assert real_cal.is_open(clock.now_et) is False
            assert events_order == []
            assert sched._news_deferral is ep_ref
            assert sched._news_deferral == ep_snap
            assert news_runs == []

            # Recovered open tick in same ET session: positive read-back of decision (no 2nd append),
            # append research leg once, then 1 keyed alert admission, then 1 launch clearing episode
            await clock.advance(30)
            await real_cal.refresh()
            assert real_cal.is_open(clock.now_et) is True
            rec_obs_b = await _run_aged_real_cal_tick(
                sched, real_cal, clock, monkeypatch, age_s=0.0
            )
            assert len(rec_obs_b) >= 1
            assert all(
                src is MarketSource.LIVE and st is MarketStatus.OPEN and res is True
                for src, st, _age, res in rec_obs_b
            )

            assert sched._news_deferral is None
            assert ao_calls == ["decision", "research.news_deferral"]
            assert events_order == [
                "read:decision",
                "read:research.news_deferral",
                "ao:research.news_deferral",
                f"alert:news-deferral-bound:{ep_window}",
            ]
            assert len(news_runs) == 1
            monkeypatch.setattr(sched.journal, "read", orig_read)
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
        finally:
            monkeypatch.setattr(journal_mod.os, "close", real_close)
            sched.ledger.store.close()

    async def _run_c() -> None:
        case_dir = tmp_path / "j8_1c"
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            case_dir,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            real_alerts=True,
        )
        hold_obstruction = asyncio.Event()
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            ao_calls: list[str] = []
            orig_ao = sched.journal.append_outcome
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (ao_calls.append(kind), orig_ao(kind, **kw))[1],
            )
            alert_calls = 0
            orig_alert = sched.alerts.alert

            def _spy_alert(*a, **kw):
                nonlocal alert_calls
                alert_calls += 1
                return orig_alert(*a, **kw)

            monkeypatch.setattr(sched.alerts, "alert", _spy_alert)

            # Put an active 'live_news' task in _job_tasks so real _schedule_job declines
            sched._job_tasks["live_news"] = asyncio.create_task(hold_obstruction.wait())
            await sched._tick(clock.now_et)
            if sched._order_task is not None:
                await sched._order_task

            ep_after = sched._news_deferral
            assert ep_after is not None
            assert ep_after.bound_latched is True
            assert ep_after.bound_published is True
            assert ep_after.decision_state is sched_mod._DeferralLegState.CONFIRMED
            assert ep_after.deferral_state is sched_mod._DeferralLegState.CONFIRMED
            assert ao_calls == ["decision", "research.news_deferral"]
            assert alert_calls == 1
            assert len(sched.alerts.outbox) == 1
            assert news_runs == []
            ep_snap = replace(ep_after)

            # One more obstructed tick: same episode and receipts remain, zero new appends/admissions
            await clock.advance(30)
            await sched._tick(clock.now_et)
            if sched._order_task is not None:
                await sched._order_task
            assert sched._news_deferral is ep_after
            assert sched._news_deferral == ep_snap
            assert ao_calls == ["decision", "research.news_deferral"]
            assert alert_calls == 1
            assert news_runs == []

            # Remove obstruction and verify one successful schedule clears the episode
            hold_obstruction.set()
            await sched._job_tasks["live_news"]
            await sched._collect_finished_jobs()
            await clock.advance(30)
            await _step_scheduler_tick(sched, clock)

            assert sched._news_deferral is None
            assert len(news_runs) == 1
            assert ao_calls == ["decision", "research.news_deferral"]
            assert alert_calls == 1
            assert len(sched.alerts.outbox) == 1
            assert _count_z2_records(sched.journal, ep_window, 1500.0) == (1, 1)
        finally:
            hold_obstruction.set()
            if "live_news" in sched._job_tasks:
                await asyncio.gather(sched._job_tasks["live_news"], return_exceptions=True)
            sched.ledger.store.close()

    async def _run_d(mode: str, *, day2_busy: bool, preopen_rollover: bool = False) -> None:
        case_dir = tmp_path / f"j8_1d_{mode}_{day2_busy}_{preopen_rollover}"
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            case_dir, monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        real_write = journal_mod.os.write
        try:
            await _step_scheduler_tick(sched, clock)
            old_window = sched._news_deferral.first_window
            await clock.advance(1500)
            busy[0] = False

            step = 0
            ao_windows: list[str] = []
            orig_ao = sched.journal.append_outcome

            def _fault_write(fd: int, buf: bytes | memoryview) -> int:
                nonlocal step
                step += 1
                if mode == "z7_c":
                    if step == 1:
                        return real_write(fd, bytes(buf)[:10])
                    if step == 2:
                        raise OSError(errno.ENOSPC, "enospc")
                elif mode == "z7_d" and step == 1:
                    raise OSError(errno.EIO, "eio")
                return real_write(fd, buf)

            monkeypatch.setattr(journal_mod.os, "write", _fault_write)
            monkeypatch.setattr(
                sched.journal,
                "append_outcome",
                lambda kind, /, **kw: (
                    ao_windows.append(str(kw.get("window_key", ""))),
                    orig_ao(kind, **kw),
                )[1],
            )

            for _ in range(6):
                await _step_scheduler_tick(sched, clock)
                await clock.advance(30)
            assert news_runs == []
            assert ao_windows == [old_window]
            monkeypatch.setattr(journal_mod.os, "write", real_write)

            # One transient false tick on day 1 before real rollover: episode must NOT clear on day 1
            ep_day1 = sched._news_deferral
            assert ep_day1 is not None
            ep_day1_snap = replace(ep_day1)
            sched.calendar.state = MarketState(
                MarketStatus.CLOSED, MarketSource.LIVE, sched.calendar.session
            )
            await _step_scheduler_tick(sched, clock)
            assert sched._news_deferral is ep_day1
            assert sched._news_deferral == ep_day1_snap
            assert news_runs == []

            if preopen_rollover:
                preopen_et = datetime(2026, 11, 30, 9, 0, tzinfo=ET)
                await clock.advance((preopen_et - clock.now_et).total_seconds())
                await _step_scheduler_tick(sched, clock)
                assert sched._news_deferral is None
                assert news_runs == []

            # Advance to next trading day (Monday 2026-11-30 10:00 ET) with open session
            target_et = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
            busy[0] = day2_busy
            await clock.advance((target_et - clock.now_et).total_seconds())
            sched.calendar.session = Session(
                target_et.date(),
                target_et.replace(hour=9, minute=30),
                target_et.replace(hour=16, minute=0),
            )
            sched.calendar.state = MarketState(
                MarketStatus.OPEN, MarketSource.LIVE, sched.calendar.session
            )
            seen_before_day2_drive: list[object] = []
            orig_dln = sched._drive_live_news

            async def _spy_dln(now_arg, day_arg, wkey_arg):
                seen_before_day2_drive.append(sched._news_deferral)
                return await orig_dln(now_arg, day_arg, wkey_arg)

            sched._drive_live_news = _spy_dln
            try:
                await _step_scheduler_tick(sched, clock)
            finally:
                sched._drive_live_news = orig_dln
            assert seen_before_day2_drive == [None]

            assert ao_windows == [old_window]
            if not day2_busy:
                assert sched._news_deferral is None
                assert len(news_runs) == 1
            else:
                ep2 = sched._news_deferral
                assert ep2 is not None
                assert ep2.day_key == "2026-11-30"
                assert ep2.first_window.startswith("2026-11-30:")
                assert ep2.persisted_deferred_s is None
                assert ep2.decision_warned is False and ep2.deferral_warned is False
        finally:
            monkeypatch.setattr(journal_mod.os, "write", real_write)
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run_a("decision", use_real_stale_calendar=True))
        asyncio.run(_run_a("research.news_deferral", use_real_stale_calendar=False))
        asyncio.run(_run_b())
        asyncio.run(_run_c())
        asyncio.run(_run_d("z7_c", day2_busy=False))
        asyncio.run(_run_d("z7_d", day2_busy=False))
        asyncio.run(_run_d("z7_d", day2_busy=False, preopen_rollover=True))
        asyncio.run(_run_d("z7_d", day2_busy=True))


def test_j8_2_unknown_leg_raised_read_no_extra_warning_and_cancel_propagates(
    tmp_path, monkeypatch, caplog
):
    """J8-2 (1a4ef9aa lines 43-51):
    (a) Set decision leg (and separately research.news_deferral leg) UNKNOWN by first-write EIO,
        append b'\\xff\\xfe\\n' to the real journal file, run N = 6 ticks -> strictly one
        stock_agent.scheduler WARNING across the whole episode with args (ep_window, leg), zero
        append_outcome retries for that leg, no alert, no launch, protection advances every tick.
    (b) Stub journal.read raising asyncio.CancelledError on an UNKNOWN leg propagates out of tick."""
    import errno
    import logging
    import stock_agent.journal as journal_mod

    async def _run_corrupt_read(unknown_leg: str) -> None:
        case_dir = tmp_path / f"j8_2a_{unknown_leg}"
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, alerts_log = _make_r565_scheduler(
            case_dir,
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        real_write = journal_mod.os.write
        with _RawRecordCaptureHandler("stock_agent.scheduler", logging.WARNING) as raw_sched:
            try:
                await _step_scheduler_tick(sched, clock)
                ep_window = sched._news_deferral.first_window
                await clock.advance(1500)
                busy[0] = False

                faulted = False
                ao_calls: list[str] = []
                orig_ao = sched.journal.append_outcome

                def _eio_once(fd: int, buf: bytes | memoryview) -> int:
                    nonlocal faulted
                    raw = bytes(buf)
                    if not faulted:
                        if unknown_leg == "decision" and b'"kind":"decision"' in raw:
                            faulted = True
                            raise OSError(errno.EIO, "j8_2 decision eio")
                        if (
                            unknown_leg == "research.news_deferral"
                            and b'"status":"bound_exceeded"' in raw
                        ):
                            faulted = True
                            raise OSError(errno.EIO, "j8_2 research eio")
                    return real_write(fd, buf)

                monkeypatch.setattr(journal_mod.os, "write", _eio_once)
                monkeypatch.setattr(
                    sched.journal,
                    "append_outcome",
                    lambda kind, /, **kw: (ao_calls.append(kind), orig_ao(kind, **kw))[1],
                )

                caplog.clear()
                raw_sched.clear()

                # Transition tick -> sets target leg UNKNOWN and emits the single transition warning
                p0 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p0 + 1
                ao_after_transition = list(ao_calls)

                # Append invalid UTF-8 bytes to current real journal file so Journal.read raises UnicodeDecodeError
                jpath = sched.journal.path_for(clock.now_utc())
                with open(jpath, "ab") as f_corrupt:
                    f_corrupt.write(b"\xff\xfe\n")
                with pytest.raises(UnicodeDecodeError):
                    list(sched.journal.read(kinds={unknown_leg}))

                for _ in range(6):
                    await clock.advance(30)
                    p_tick = prot[0]
                    await _step_scheduler_tick(sched, clock)
                    assert prot[0] == p_tick + 1

                assert ao_calls == ao_after_transition
                assert ao_calls.count(unknown_leg) == 1
                assert alerts_log == []
                assert news_runs == []

                assert len(raw_sched.records) == 1
                lvl, _msg, args, exc_info, formatted = raw_sched.records[0]
                assert lvl == logging.WARNING
                assert args == (ep_window, unknown_leg)
                assert exc_info is None
                assert (
                    formatted
                    == f"live_news blocked: deferral journal leg unconfirmed: window={ep_window} leg={unknown_leg}"
                )
                sched_warns = [
                    r
                    for r in caplog.records
                    if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
                ]
                assert len(sched_warns) == 1
                if sched_warns[0].args:
                    assert sched_warns[0].args == (ep_window, unknown_leg)
            finally:
                monkeypatch.setattr(journal_mod.os, "write", real_write)
                sched.ledger.store.close()

    async def _run_cancel_propagates() -> None:
        case_dir = tmp_path / "j8_2b_cancel"
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, _ = _make_r565_scheduler(
            case_dir, monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            await clock.advance(1500)
            busy[0] = False
            sched._news_deferral.persisted_deferred_s = 1500.0
            sched._news_deferral.decision_state = sched_mod._DeferralLegState.UNKNOWN
            sched._news_deferral.decision_warned = True

            def _cancel_read(*a, **kw):
                raise asyncio.CancelledError()

            monkeypatch.setattr(sched.journal, "read", _cancel_read)
            with pytest.raises(asyncio.CancelledError):
                await _step_scheduler_tick(sched, clock)
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run_corrupt_read("decision"))
        asyncio.run(_run_corrupt_read("research.news_deferral"))
        asyncio.run(_run_cancel_propagates())


def test_j8_3_same_finite_bound_lossless_int_and_forged_record_refusal(
    tmp_path, monkeypatch, caplog
):
    """J8-3 (1a4ef9aa lines 52-60):
    (a) Unit, both matchers: stored bound 9007199254740992.0 against record integer
        9007199254740993 does NOT match; 9007199254740992 (int) and 9007199254740992.0 match;
        True, False, NaN, inf, -inf, and -1 are rejected.
    (b) Scheduler level: DB bound row at 9007199254740992.0 and UNKNOWN decision leg with a
        forged decision record carrying 9007199254740993 on disk -> no confirmation, admission,
        or launch, and no log record contains the forged value."""
    import logging

    ep_w = "2026-11-27:199"
    stored = 9007199254740992.0
    forged_int = 9007199254740993
    exact_int = 9007199254740992

    def _dec_rec(val: object) -> dict[str, object]:
        return {
            "kind": "decision",
            "event": "job_finished",
            "job": "live_news_deferral",
            "window_key": ep_w,
            "status": JobStatus.FAILED.value,
            "intent_ids": [],
            "detail": {"reason": "deferral_bound_exceeded", "deferred_s": val},
        }

    def _bound_rec(val: object) -> dict[str, object]:
        return {
            "kind": "research.news_deferral",
            "status": "bound_exceeded",
            "reason": "deferral_bound_exceeded",
            "window_key": ep_w,
            "deferred_s": val,
        }

    # (a) Unit checks on both matchers
    assert sched_mod._matches_deferral_decision_record(_dec_rec(forged_int), ep_w, stored) is False
    assert sched_mod._matches_deferral_bound_record(_bound_rec(forged_int), ep_w, stored) is False

    assert sched_mod._matches_deferral_decision_record(_dec_rec(exact_int), ep_w, stored) is True
    assert sched_mod._matches_deferral_bound_record(_bound_rec(exact_int), ep_w, stored) is True
    assert sched_mod._matches_deferral_decision_record(_dec_rec(stored), ep_w, stored) is True
    assert sched_mod._matches_deferral_bound_record(_bound_rec(stored), ep_w, stored) is True

    for bad in (True, False, float("nan"), float("inf"), float("-inf"), -1, -1.0, 10**400):
        assert sched_mod._matches_deferral_decision_record(_dec_rec(bad), ep_w, stored) is False
        assert sched_mod._matches_deferral_bound_record(_bound_rec(bad), ep_w, stored) is False

    # (b) Scheduler-level forged record on disk
    async def _run_sched() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        sched, alerts_log = _make_r565_scheduler(
            tmp_path / "j8_3b", monkeypatch, clock, busy_ref=busy, news_runs=news_runs
        )
        try:
            await _step_scheduler_tick(sched, clock)
            ep_window = sched._news_deferral.first_window
            now_iso = clock.now_utc().isoformat()
            with sched.ledger.store.transaction() as conn:
                conn.execute(
                    "INSERT INTO job_runs "
                    "(job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json) "
                    "VALUES ('live_news_deferral', ?, 'failed', 1, ?, ?, NULL, ?)",
                    (
                        ep_window,
                        now_iso,
                        now_iso,
                        '{"reason":"deferral_bound_exceeded","deferred_s":9007199254740992.0}',
                    ),
                )
            sched._news_deferral.persisted_deferred_s = stored
            sched._news_deferral.decision_state = sched_mod._DeferralLegState.UNKNOWN
            sched._news_deferral.decision_warned = True

            # Write forged decision record carrying 9007199254740993 directly on disk
            sched.journal.append(
                "decision",
                event="job_finished",
                job="live_news_deferral",
                window_key=ep_window,
                status=JobStatus.FAILED.value,
                intent_ids=[],
                detail={"reason": "deferral_bound_exceeded", "deferred_s": forged_int},
            )
            disk_recs = [
                r
                for r in sched.journal.read(kinds={"decision"})
                if r.get("job") == "live_news_deferral"
            ]
            assert len(disk_recs) == 1
            assert type(disk_recs[0]["detail"]["deferred_s"]) is int
            assert disk_recs[0]["detail"]["deferred_s"] == forged_int

            await clock.advance(1500)
            busy[0] = False
            caplog.clear()
            await _step_scheduler_tick(sched, clock)

            assert sched._news_deferral is not None
            assert sched._news_deferral.decision_state is sched_mod._DeferralLegState.UNKNOWN
            assert sched._news_deferral.bound_published is False
            assert sched._news_deferral.bound_latched is False
            assert alerts_log == []
            assert news_runs == []
            for rec in caplog.records:
                assert str(forged_int) not in rec.getMessage()
                assert str(forged_int) not in repr(rec.args)
        finally:
            sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run_sched())


def test_j8_4a_append_outcome_finally_close_semantics_and_ast(tmp_path, monkeypatch):
    """J8-4a (1a4ef9aa lines 61-69):
    (i) Full write, then close raises OSError -> UNKNOWN, seq burned, health errors +1, no ACK.
    (ii) Write raises OSError(EIO) and close raises _CloseErr(Exception) -> UNKNOWN, logged err
         class is 'OSError', not '_CloseErr'.
    (iii) Write raises KeyboardInterrupt and close raises _CloseErr -> KeyboardInterrupt
          propagates and journal._lock.acquire(blocking=False) is True.
    (iv) close is called strictly once in each case.
    (v) AST check: append_outcome has a Try whose finalbody calls os.close."""
    import errno
    import inspect
    import logging
    import stock_agent.journal as journal_mod
    from stock_agent.journal import JournalAppendOutcome, JournalAppendStatus

    class _CloseErr(Exception):
        pass

    fixed_now = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    j = Journal(tmp_path / "j8_4a", clock=lambda: fixed_now)
    assert j.append("seed", x=1) == 1

    real_write = journal_mod.os.write
    real_close = journal_mod.os.close

    # (i) Full write, then close raises OSError -> UNKNOWN, seq 2 burned, errors +1, close called once
    close_calls_i = 0

    def _close_i(fd: int) -> None:
        nonlocal close_calls_i
        close_calls_i += 1
        real_close(fd)
        raise OSError(errno.EIO, "close fail i")

    err0 = j.health().errors
    with monkeypatch.context() as mp:
        mp.setattr(journal_mod.os, "close", _close_i)
        out_i = j.append_outcome("decision", event="case_i")
    assert out_i == JournalAppendOutcome(JournalAppendStatus.UNKNOWN, None)
    assert close_calls_i == 1
    assert j.health().errors == err0 + 1
    assert j.health().ok is False
    assert j.health().last_error == "OSError: UNKNOWN"
    assert j.append("after_i", x=2) == 3  # seq 2 was burned

    # (ii) Write raises OSError(EIO), close raises _CloseErr -> UNKNOWN, logged err is 'OSError'
    close_calls_ii = 0

    def _write_ii(fd: int, buf: bytes | memoryview) -> int:
        raise OSError(errno.EIO, "write eio ii")

    def _close_ii(fd: int) -> None:
        nonlocal close_calls_ii
        close_calls_ii += 1
        real_close(fd)
        raise _CloseErr("close err ii")

    with _RawRecordCaptureHandler("stock_agent.journal", logging.ERROR) as raw_j:
        with monkeypatch.context() as mp:
            mp.setattr(journal_mod.os, "write", _write_ii)
            mp.setattr(journal_mod.os, "close", _close_ii)
            out_ii = j.append_outcome("decision", event="case_ii")
    assert out_ii == JournalAppendOutcome(JournalAppendStatus.UNKNOWN, None)
    assert close_calls_ii == 1
    assert j.health().last_error == "OSError: UNKNOWN"
    assert len(raw_j.records) == 1
    assert raw_j.records[0][2] == ("decision", "UNKNOWN", "OSError")
    assert "_CloseErr" not in raw_j.records[0][4]
    assert j.append("after_ii", x=3) == 5  # seq 4 burned

    # (iii) Write raises KeyboardInterrupt, close raises _CloseErr -> KeyboardInterrupt propagates, lock released
    close_calls_iii = 0

    def _write_iii(fd: int, buf: bytes | memoryview) -> int:
        raise KeyboardInterrupt("kb int")

    def _close_iii(fd: int) -> None:
        nonlocal close_calls_iii
        close_calls_iii += 1
        real_close(fd)
        raise _CloseErr("close err iii")

    with monkeypatch.context() as mp:
        mp.setattr(journal_mod.os, "write", _write_iii)
        mp.setattr(journal_mod.os, "close", _close_iii)
        with pytest.raises(KeyboardInterrupt):
            j.append_outcome("decision", event="case_iii")
    assert close_calls_iii == 1
    acquired = j._lock.acquire(blocking=False)
    try:
        assert acquired is True
    finally:
        if acquired:
            j._lock.release()

    # (v) AST check: append_outcome has an ast.Try whose body calls os.open and finalbody calls os.close
    mod_tree = ast.parse(Path(inspect.getsourcefile(Journal)).read_text(encoding="utf-8"))
    ao_fn = None
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.FunctionDef) and node.name == "append_outcome":
            ao_fn = node
            break
    assert ao_fn is not None

    def _calls_os_attr(stmts: list[ast.stmt], attr_name: str) -> bool:
        mod_tmp = ast.Module(body=stmts, type_ignores=[])
        for sub in ast.walk(mod_tmp):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == attr_name
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "os"
            ):
                return True
        return False

    def _calls_os_close(stmts: list[ast.stmt]) -> bool:
        return _calls_os_attr(stmts, "close")

    assert any(
        isinstance(sub, ast.Try)
        and _calls_os_attr(sub.body, "open")
        and sub.finalbody
        and _calls_os_close(sub.finalbody)
        for sub in ast.walk(ao_fn)
    ), "append_outcome must place os.open inside the body of the same try...finally whose finalbody calls os.close"


def test_j8_4a_ai_post_open_pre_write_line_interrupt_closes_fd(tmp_path, monkeypatch):
    """A3 / (A-i) (Test 7839e4b2 lines 19-25, Security f068ae7a line 87, Risk 06d3d79a line 11):
    Line-event KeyboardInterrupt injection across every non-NOP line event in Journal.append_outcome
    from frame.f_locals.get('fd') is not None up to the first call of os.write:
    - Non-vacuity: >= 1 injection point, covering every non-NOP statement line between fd binding and os.write.
    - At every point on a fresh Journal: KeyboardInterrupt propagates, os.fstat(fd) raises EBADF,
      journal._lock.acquire(blocking=False) is True, and the target file holds 0 bytes."""
    import dis
    import errno
    import inspect
    import os
    import sys
    import stock_agent.journal as journal_mod

    ao_code = Journal.append_outcome.__code__
    instructions = list(dis.get_instructions(ao_code))
    op_by_offset = {ins.offset: ins.opname for ins in instructions}

    src_path = Path(inspect.getsourcefile(Journal))
    mod_tree = ast.parse(src_path.read_text(encoding="utf-8"))
    ao_fn = next(
        node
        for node in ast.walk(mod_tree)
        if isinstance(node, ast.FunctionDef) and node.name == "append_outcome"
    )
    open_line = next(
        sub.lineno
        for sub in ast.walk(ao_fn)
        if isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Attribute)
        and sub.func.attr == "open"
        and isinstance(sub.func.value, ast.Name)
        and sub.func.value.id == "os"
    )
    write_line = next(
        sub.lineno
        for sub in ast.walk(ao_fn)
        if isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Attribute)
        and sub.func.attr == "write"
        and isinstance(sub.func.value, ast.Name)
        and sub.func.value.id == "os"
    )
    cur_lineno: int | None = None
    non_nop_by_line: dict[int, bool] = {}
    for ins in instructions:
        # Python 3.13 made Instruction.starts_line a bool and added line_number
        # (https://docs.python.org/3/library/dis.html#dis.Instruction)
        starts = ins.starts_line
        if isinstance(starts, bool):
            starts = ins.line_number if starts else None
        if starts is not None:
            cur_lineno = starts
        if cur_lineno is not None and open_line < cur_lineno <= write_line:
            non_nop_by_line.setdefault(cur_lineno, False)
            if ins.opname != "NOP":
                non_nop_by_line[cur_lineno] = True
    expected_non_nop_lines = {ln for ln, has_non_nop in non_nop_by_line.items() if has_non_nop}
    assert len(expected_non_nop_lines) >= 1

    fixed_now = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    real_open = journal_mod.os.open
    real_write = journal_mod.os.write
    real_close = journal_mod.os.close

    # Discovery pass to enumerate every eligible non-NOP line event k = 0 .. N-1
    discovered_lines: list[int] = []
    disc_write_entered = False
    disc_j = Journal(tmp_path / "ai_discover", clock=lambda: fixed_now)

    def _disc_write(fd: int, buf: bytes | memoryview) -> int:
        nonlocal disc_write_entered
        disc_write_entered = True
        return real_write(fd, buf)

    def _disc_trace(frame, event, arg):
        if frame.f_code is not ao_code:
            return None
        frame.f_trace_opcodes = False
        if (
            event == "line"
            and not disc_write_entered
            and frame.f_locals.get("fd") is not None
            and op_by_offset.get(frame.f_lasti) != "NOP"
        ):
            discovered_lines.append(frame.f_lineno)
        return _disc_trace

    prev_trace = sys.gettrace()
    with monkeypatch.context() as mp:
        mp.setattr(journal_mod.os, "write", _disc_write)
        sys.settrace(_disc_trace)
        try:
            disc_j.append_outcome("decision", probe="discover")
        finally:
            sys.settrace(prev_trace)

    assert len(discovered_lines) >= 1
    assert set(discovered_lines) == expected_non_nop_lines

    for k, expected_lineno in enumerate(discovered_lines):
        j_k = Journal(tmp_path / f"ai_k_{k}", clock=lambda: fixed_now)
        opened_fds: list[int] = []
        write_entered = False
        seen_idx = 0
        injected_lineno: int | None = None

        def _spy_open(path_arg, flags, mode=0o777):
            fd_val = real_open(path_arg, flags, mode)
            opened_fds.append(fd_val)
            return fd_val

        def _spy_write(fd_arg: int, buf: bytes | memoryview) -> int:
            nonlocal write_entered
            write_entered = True
            return real_write(fd_arg, buf)

        def _inject_trace(frame, event, arg):
            nonlocal seen_idx, injected_lineno
            if frame.f_code is not ao_code:
                return None
            frame.f_trace_opcodes = False
            if (
                event == "line"
                and not write_entered
                and frame.f_locals.get("fd") is not None
                and op_by_offset.get(frame.f_lasti) != "NOP"
            ):
                cur_idx = seen_idx
                seen_idx += 1
                if cur_idx == k:
                    injected_lineno = frame.f_lineno
                    raise KeyboardInterrupt(f"ai_inject_{k}")
            return _inject_trace

        fstat_errno: int | None = None
        try:
            prev_t = sys.gettrace()
            with monkeypatch.context() as mp:
                mp.setattr(journal_mod.os, "open", _spy_open)
                mp.setattr(journal_mod.os, "write", _spy_write)
                sys.settrace(_inject_trace)
                try:
                    with pytest.raises(KeyboardInterrupt):
                        j_k.append_outcome("decision", probe=f"k_{k}")
                finally:
                    sys.settrace(prev_t)

            assert injected_lineno == expected_lineno
            assert len(opened_fds) == 1
            try:
                os.fstat(opened_fds[0])
            except OSError as exc:
                fstat_errno = exc.errno
            assert fstat_errno == errno.EBADF, (
                f"fd leaked open at k={k} line={injected_lineno}"
            )
            acquired = j_k._lock.acquire(blocking=False)
            try:
                assert acquired is True
            finally:
                if acquired:
                    j_k._lock.release()
            target_path = j_k.path_for(fixed_now)
            assert not target_path.exists() or target_path.stat().st_size == 0
        finally:
            for fd_rem in opened_fds:
                try:
                    real_close(fd_rem)
                except OSError:
                    pass


def test_j8_4b_append_outcome_kind_str_guard_sanitization_and_durable_fsync(
    tmp_path, monkeypatch, caplog
):
    """J8-4b (1a4ef9aa lines 70-76):
    - class K(str) whose __str__ raises ValueError carrying a synthetic marker: returns NO_BYTES with
      seq None, next plain append gets unburned seq, health errors +1 and last_error ==
      'ValueError: NO_BYTES', strictly one stock_agent.journal ERROR with args
      ('<invalid>', 'NO_BYTES', 'ValueError') and no exc_info, marker absent from logs/health,
      zero bytes written.
    - Durable case: K('x') whose __str__ returns 'order' is fsynced strictly once."""
    import logging
    import stock_agent.journal as journal_mod
    from stock_agent.journal import JournalAppendOutcome, JournalAppendStatus

    marker_k = "SYNTHETIC" + "_MARKER_K"

    class _RaisingK(str):
        def __str__(self) -> str:
            raise ValueError(marker_k)

    class _DurableK(str):
        def __str__(self) -> str:
            return "order"

    fixed_now = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    j = Journal(tmp_path / "j8_4b_bad", clock=lambda: fixed_now)
    assert j.append("seed", n=1) == 1
    jpath = j.path_for(fixed_now)
    bytes_before = jpath.read_bytes()
    err0 = j.health().errors

    with caplog.at_level(logging.DEBUG):
        with _RawRecordCaptureHandler("stock_agent.journal", logging.ERROR) as raw_j:
            caplog.clear()
            out_bad = j.append_outcome(_RaisingK("ignored"), payload="x")

            assert out_bad == JournalAppendOutcome(JournalAppendStatus.NO_BYTES, None)
            assert jpath.read_bytes() == bytes_before  # zero bytes written
            assert j.health().errors == err0 + 1
            assert j.health().ok is False
            assert j.health().last_error == "ValueError: NO_BYTES"
            assert marker_k not in repr(j.health())

            assert len(raw_j.records) == 1
            lvl, _msg, args, exc_info, formatted = raw_j.records[0]
            assert lvl == logging.ERROR
            assert args == ("<invalid>", "NO_BYTES", "ValueError")
            assert exc_info is None
            assert (
                formatted
                == "journal append_outcome failed: kind=<invalid> outcome=NO_BYTES err=ValueError"
            )
            j_recs = [r for r in caplog.records if r.name == "stock_agent.journal"]
            assert len(j_recs) == 1
            if j_recs[0].args:
                assert j_recs[0].args == ("<invalid>", "NO_BYTES", "ValueError")
            assert j_recs[0].exc_info is None
            for rec in caplog.records:
                assert marker_k not in rec.getMessage()
                assert marker_k not in repr(rec.args)

    # Next plain append gets the unburned seq (2)
    assert j.append("after", n=2) == 2

    # Durable case: _DurableK("x") is NOT in _DURABLE_KINDS by str equality/hash, but str(kind) == "order"
    dk = _DurableK("x")
    assert dk not in journal_mod._DURABLE_KINDS
    j_dur = Journal(tmp_path / "j8_4b_durable", clock=lambda: fixed_now, fsync_all=False)
    fsync_fds: list[int] = []
    real_fsync = journal_mod.os.fsync
    monkeypatch.setattr(
        journal_mod.os,
        "fsync",
        lambda fd: fsync_fds.append(fd) or real_fsync(fd),
    )
    out_dur = j_dur.append_outcome(dk, symbol="AAPL")
    assert out_dur == JournalAppendOutcome(JournalAppendStatus.ACK, 1)
    assert len(fsync_fds) == 1
    written_recs = list(j_dur.read())
    assert len(written_recs) == 1 and written_recs[0]["kind"] == "order"


def test_j8_5_injected_alert_property_raising_guarded_and_cancel_propagates(
    tmp_path, monkeypatch, caplog
):
    """J8-5 (1a4ef9aa lines 77-83):
    Full tick with both journal legs confirmed and an injected sink whose .alert property raises
    RuntimeError carrying a synthetic marker:
    - Tick returns normally; bound_published and bound_latched stay False; no launch; zero _report_exception.
    - Strictly one scheduler WARNING with args (ep_window, 'alert', 'RuntimeError') and no exc_info.
    - Protection advances; marker absent from logs, journal file, and health; next tick looks up
      the property again (count == 2).
    - Property raising asyncio.CancelledError propagates out of the tick."""
    import logging

    marker_a = "SYNTHETIC" + "_MARKER_ALERT"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        clock = FakeLoopClock(loop, datetime(2026, 11, 27, 10, 0, tzinfo=ET))
        busy = [True]
        news_runs: list[datetime] = []
        prot = [0]
        sched, _ = _make_r565_scheduler(
            tmp_path / "j8_5",
            monkeypatch,
            clock,
            busy_ref=busy,
            news_runs=news_runs,
            protection_counter=prot,
        )
        reported: list[object] = []
        monkeypatch.setattr(
            sched,
            "_report_exception",
            lambda *a, **kw: asyncio.sleep(0, result=reported.append(a)),
        )

        lookup_count = 0

        class _RaisingAlertSink:
            @property
            def alert(self):
                nonlocal lookup_count
                lookup_count += 1
                raise RuntimeError(marker_a)

        class _CancelAlertSink:
            @property
            def alert(self):
                raise asyncio.CancelledError()

        sched.alerts = _RaisingAlertSink()

        with _RawRecordCaptureHandler("stock_agent.scheduler", logging.WARNING) as raw_sched:
            try:
                await _step_scheduler_tick(sched, clock)
                ep_window = sched._news_deferral.first_window
                await clock.advance(1500)
                busy[0] = False

                caplog.clear()
                raw_sched.clear()
                p0 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p0 + 1
                assert lookup_count == 1
                assert sched._news_deferral.decision_state is sched_mod._DeferralLegState.CONFIRMED
                assert sched._news_deferral.deferral_state is sched_mod._DeferralLegState.CONFIRMED
                assert sched._news_deferral.bound_published is False
                assert sched._news_deferral.bound_latched is False
                assert news_runs == []
                assert reported == []

                assert len(raw_sched.records) == 1
                lvl, _msg, args, exc_info, formatted = raw_sched.records[0]
                assert lvl == logging.WARNING
                assert args == (ep_window, "alert", "RuntimeError")
                assert exc_info is None
                assert (
                    formatted
                    == f"live_news deferral leg unconfirmed: window={ep_window} leg=alert err=RuntimeError"
                )
                sched_warns = [
                    r
                    for r in caplog.records
                    if r.name == "stock_agent.scheduler" and r.levelno >= logging.WARNING
                ]
                assert len(sched_warns) == 1
                if sched_warns[0].args:
                    assert sched_warns[0].args == (ep_window, "alert", "RuntimeError")
                assert sched_warns[0].exc_info is None

                # Next tick looks up the property again (count == 2) and protection advances
                await clock.advance(30)
                p1 = prot[0]
                await _step_scheduler_tick(sched, clock)
                assert prot[0] == p1 + 1
                assert lookup_count == 2
                assert sched._news_deferral.bound_published is False
                assert sched._news_deferral.bound_latched is False
                assert news_runs == []
                assert reported == []

                for rec in caplog.records:
                    assert marker_a not in rec.getMessage()
                    assert marker_a not in repr(rec.args)
                for p in sched.journal.files():
                    assert marker_a not in p.read_text(encoding="utf-8")
                assert marker_a not in repr(sched.journal.health())

                # Cancellation propagates out of the tick
                sched.alerts = _CancelAlertSink()
                await clock.advance(30)
                with pytest.raises(asyncio.CancelledError):
                    await _step_scheduler_tick(sched, clock)
            finally:
                sched.ledger.store.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run())


def test_ng1_parse_verified_deferral_detail_direct_unit():
    """NG-1 (1a4ef9aa lines 98-101; 12c2a881 line 8): direct unit test of
    _parse_verified_deferral_detail over BLOB bytes, 1e999, NaN/Infinity tokens, duplicate
    reason, duplicate deferred_s, and canonical text."""
    fn = rs_mod._parse_verified_deferral_detail

    assert fn(b'{"reason":"deferral_bound_exceeded","deferred_s":1500.0}') is None
    assert fn('{"reason":"deferral_bound_exceeded","deferred_s":1e999}') is None
    assert fn('{"reason":"deferral_bound_exceeded","deferred_s":NaN}') is None
    assert fn('{"reason":"deferral_bound_exceeded","deferred_s":Infinity}') is None
    assert fn('{"reason":"deferral_bound_exceeded","deferred_s":-Infinity}') is None
    assert (
        fn('{"reason":"other","reason":"deferral_bound_exceeded","deferred_s":1500.0}')
        is None
    )
    assert (
        fn(
            '{"reason":"deferral_bound_exceeded","reason":"deferral_bound_exceeded","deferred_s":1500.0}'
        )
        is None
    )
    assert (
        fn('{"reason":"deferral_bound_exceeded","deferred_s":10.0,"deferred_s":1500.0}')
        is None
    )
    assert (
        fn('{"reason":"deferral_bound_exceeded","deferred_s":1500.0,"deferred_s":1500.0}')
        is None
    )

    canonical = fn('{"reason":"deferral_bound_exceeded","deferred_s":1500.0}')
    assert canonical == ({"reason": "deferral_bound_exceeded", "deferred_s": 1500.0}, 1500.0)
    assert canonical is not None and type(canonical[1]) is float
