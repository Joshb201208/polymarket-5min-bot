"""Offline coverage for optional desk provider bootstrap and scheduler ownership."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest

from stock_agent import config as config_helpers
from stock_agent import scheduler
from stock_agent.config import Config
from stock_agent.health import HealthState
from stock_agent.http_safety import DataHttpClient
from stock_agent.market_calendar import GateDecision
from stock_agent.options_desk_schedule import DeskSchedule, Nomination
from stock_agent.options_provider_runtime import OptionsProviderRuntime

ET = ZoneInfo("America/New_York")
START = datetime(2026, 11, 27, 9, 45, tzinfo=ET)
END = START.replace(hour=12, minute=50)


def config(tmp_path, *, desk, engine):
    conf = Config(DATA_DIR=tmp_path)
    conf.OPTIONS_DESK_ENABLED = desk
    conf.OPTIONS_ENGINE_V2 = engine
    return conf


@pytest.mark.parametrize(("desk", "engine"), [(False, False), (False, True), (True, False)])
def test_bootstrap_does_not_build_providers_unless_both_flags_are_on(tmp_path, desk, engine):
    factory = Mock()
    sched = scheduler.StockAgentScheduler(config(tmp_path, desk=desk, engine=engine), services=SimpleNamespace(
        options_snapshot_factory=factory, options_context_factory=factory,
    ))
    factory.assert_not_called()
    assert sched._desk_provider is None
    assert sched._desk_ideas is None


def test_bootstrap_wires_funnel_and_hook_owners_without_transport_until_probe(tmp_path, monkeypatch):
    asyncio.run(check_bootstrap_and_probe(tmp_path, monkeypatch))


async def check_bootstrap_and_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "_now_utc", lambda: START)
    conf = config(tmp_path, desk=True, engine=True)
    conf.UNUSUAL_WHALES_ENABLED = True
    conf.UNUSUAL_WHALES_API_KEY = "-".join(("synthetic", "uw"))
    conf.OPENAI_API_KEY = ""
    health = SimpleNamespace(record_options_health=Mock())
    requests = []

    def handle(req):
        requests.append(req)
        if req.url.host == "data.alpaca.markets":
            return httpx.Response(403, json={"message": "synthetic feed unavailable"})
        return httpx.Response(200, json={"data": []})

    snapshot = SimpleNamespace(load=AsyncMock(return_value=None), options_vol=AsyncMock(), earnings=AsyncMock(),
                               poll=AsyncMock())
    context = SimpleNamespace(context=Mock(), prepare=AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as raw:
        services = SimpleNamespace(options_snapshot_factory=Mock(return_value=snapshot),
                                   options_context_factory=Mock(return_value=context), options_uw_http=raw,
                                   http=DataHttpClient(conf, client=raw), health=health)
        sched = scheduler.StockAgentScheduler(conf, services=services)
        provider = sched._desk_provider
        assert requests == []
        assert provider.orats.http is sched.http
        assert services.options_snapshot_factory.call_args.kwargs["options"] is sched.options
        assert services.options_snapshot_factory.call_args.kwargs["short_vol_brake"] == provider.short_vol_brake
        assert services.options_context_factory.call_args.kwargs["options"]() is sched.options
        assert sched.options._desk.context is context.context
        assert sched.options._desk.vol is snapshot.options_vol
        assert sched.options._desk.earnings is snapshot.earnings
        nomination = Nomination("scan:AAA", "orats_scan", "AAA")
        deadline = START + timedelta(seconds=5)
        assert await sched._desk_ideas(nomination, deadline=deadline) == ()
        snapshot.load.assert_awaited_once_with(nomination, deadline=deadline)
        assert requests == []
        await provider.probe()
        got = {req.url.host: req for req in requests}
        assert len(requests) == 2 and set(got) == {"api.unusualwhales.com", "data.alpaca.markets"}
        assert got["api.unusualwhales.com"].headers.get("authorization", "").split()[0] == "Bearer"
        assert got["data.alpaca.markets"].url.params.get("feed") == "opra"
        assert ("unusual_whales", "flow", HealthState.HEALTHY) in [
            call.args for call in health.record_options_health.call_args_list
        ]
        await provider.aclose()
        assert not raw.is_closed


def test_provider_poll_is_durable_and_cannot_enqueue_after_pause(tmp_path, monkeypatch):
    asyncio.run(check_poll_and_pause(tmp_path, monkeypatch))


async def check_poll_and_pause(tmp_path, monkeypatch):
    sched = scheduler.StockAgentScheduler.__new__(scheduler.StockAgentScheduler)
    sched.config = SimpleNamespace(OPTIONS_DESK_ENABLED=True, OPTIONS_MODE="defined_risk", DATA_DIR=tmp_path)
    sched._shutdown = False
    sched._job_tasks = {}
    sched.options = object()
    sched._option_universe = lambda: ("AAA",)
    sched._options_window = lambda now: (START, END)
    sched._options_window_open = lambda now: START <= now < END
    sched._entries_enabled = lambda: True
    sched.market_gate = AsyncMock(return_value=GateDecision(True, "open"))
    state = {}
    sched._desk_schedule = DeskSchedule(SimpleNamespace(
        risk_state_get=lambda key, default: state.get(key, default), risk_state_set=state.__setitem__,
    ))
    paused = False
    monkeypatch.setattr(config_helpers, "is_options_paused", lambda conf: paused, raising=False)
    now = START + timedelta(minutes=2)
    monkeypatch.setattr(scheduler, "_now_utc", lambda: now)
    monkeypatch.setattr(scheduler, "_now_et", lambda: now)
    nomination = Nomination("flow:1", "uw_flow", "AAA")
    sched._desk_provider = SimpleNamespace(poll=AsyncMock(return_value=(nomination,)))
    sched._schedule_job = Mock()
    sched._drive_desk_provider_poll(now)
    args, kwargs = sched._schedule_job.call_args
    assert args[:2] == ("options-provider-poll", "2026-11-27:0")
    assert not kwargs["replay"]
    await args[2]()
    assert sched._desk_schedule.claim(now, START, END).nominations == (nomination,)

    async def pause_during_poll(**kwargs):
        nonlocal paused
        paused = True
        return (Nomination("flow:2", "uw_flow", "AAA"),)

    sched._desk_provider.poll = pause_during_poll
    await sched._run_desk_provider_poll()
    assert sched._desk_schedule.claim(now, START, END) is None
    assert not (await sched._option_order_gate("entry")).allowed
    assert (await sched._option_order_gate("exit")).allowed


def brake_runtime(*, reasons=(), observed=1, probation=False):
    snapshot = SimpleNamespace(as_of=START, quality="live")
    provider = OptionsProviderRuntime.__new__(OptionsProviderRuntime)
    provider._clock = lambda: START
    provider._ledger = SimpleNamespace(last_snapshot=lambda: snapshot, trading_block=lambda: None,
                                       last_reconcile=lambda: {"clean": True, "ok": True})
    brake = SimpleNamespace(reasons=reasons, state=SimpleNamespace(last_observed=observed), probation_only=probation)
    provider.context = SimpleNamespace(
        prepare=AsyncMock(return_value="prepared"), context=Mock(return_value=SimpleNamespace(
            session_index=1, brake=brake,
        )),
    )
    return provider, snapshot


@pytest.mark.parametrize(("reasons", "observed", "probation", "expected"), [
    ((), 1, False, False), ((), 1, True, False), (("desk_session_loss",), 1, False, True),
    (("desk_rolling_pause",), 1, True, True), (("desk_pnl_history_unavailable",), 1, False, None),
    ((), None, False, None),
])
def test_short_vol_brake_is_read_only_and_distinguishes_halt_from_probation(reasons, observed, probation, expected):
    provider, snapshot = brake_runtime(reasons=reasons, observed=observed, probation=probation)
    assert asyncio.run(provider.short_vol_brake(now=START, snapshot=snapshot)) is expected
    provider.context.prepare.assert_awaited_once_with(START)
    provider.context.context.assert_called_once_with(START, snapshot=snapshot, prepared="prepared", observe=False)


def test_short_vol_brake_rejects_stale_or_replaced_book_before_context():
    provider, snapshot = brake_runtime()
    assert asyncio.run(provider.short_vol_brake(now=START + timedelta(seconds=61), snapshot=snapshot)) is None
    provider.context.prepare.assert_not_awaited()

    async def replace(_):
        provider._ledger.last_snapshot = lambda: SimpleNamespace(as_of=START, quality="live")

    provider.context.prepare.side_effect = replace
    assert asyncio.run(provider.short_vol_brake(now=START, snapshot=snapshot)) is None
    provider.context.context.assert_not_called()


@pytest.mark.parametrize("code", [
    "short_vol_brake_unknown", "short_vol_halted", "orats_surface_unavailable", "orats_surface_stale",
    "macro_release_buffer", "macro_calendar_unavailable", "earnings_overlap",
])
def test_scan_journal_uses_fixed_credit_rejection_codes(code):
    provider = OptionsProviderRuntime.__new__(OptionsProviderRuntime)
    provider.snapshot = SimpleNamespace(reason=Mock(side_effect=[code, code + ": untrusted provider detail"]))
    nomination = Nomination("scan:AAA", "orats_scan", "AAA")
    assert provider.scan_reason(nomination) == code
    assert provider.scan_reason(nomination) == "no_validated_idea"
