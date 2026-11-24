"""Own the optional options desk providers and their lifecycle."""

from __future__ import annotations

import asyncio
import logging

import httpx

from stock_agent.health import HealthState
from stock_agent.options_funnel import OptionsFunnel, StrategistBudget
from stock_agent.options_strategist import OpenAIStrategist
from stock_agent.orats_client import OratsClient
from stock_agent.uw_client import UnusualWhalesClient

logger = logging.getLogger(__name__)
PROVIDER_TIMEOUT = 10
_SCAN_REASONS = frozenset({
    "earnings_calendar_unavailable", "event_outside_entry_window", "event_unconfirmed",
    "finnhub_missing_key", "no_verified_setup", "orats_disabled", "orats_earnings_unavailable",
    "orats_event_stale_or_unmatched", "orats_missing_key",
})


class OptionsProviderRuntime:
    def __init__(self, scheduler, services, hooks, *, clock):
        config = scheduler.config
        snapshot_factory = getattr(services, "options_snapshot_factory", None)
        if snapshot_factory is None:
            from stock_agent.options_snapshot_service import OptionsSnapshotService

            snapshot_factory = OptionsSnapshotService
        context_factory = getattr(services, "options_context_factory", None)
        if context_factory is None:
            from stock_agent.options_desk_context import DeskContextService

            context_factory = DeskContextService

        self.health = scheduler.health
        self.orats = OratsClient(config, http=scheduler.http, health=self.health, store=scheduler.store, now=clock)
        self.uw = UnusualWhalesClient.from_config(config, http=getattr(services, "options_uw_http", None), clock=clock)
        self.snapshot = snapshot_factory(
            config=config, orats=self.orats, uw=self.uw, options=scheduler.options, ledger=scheduler.ledger,
            prices=scheduler.prices, research_store=scheduler.research_store, clock=clock, http=scheduler.http,
        )
        self.context = context_factory(
            config=config, options=lambda: scheduler.options, ledger=scheduler.options_ledger,
            calendar=scheduler.calendar, spot=scheduler._option_spot, clock=clock,
        )
        hooks.context = self.context.context
        if hasattr(hooks, "prepare"):
            hooks.prepare = self.context.prepare
        hooks.vol = self.snapshot.options_vol
        hooks.earnings = self.snapshot.earnings
        hooks.stage_of = scheduler._option_family_stage
        self.poll = self.snapshot.poll

        budget = StrategistBudget.from_config(scheduler.store, config)
        key = getattr(config, "OPENAI_API_KEY", "")
        supplied_http = getattr(services, "options_strategist_http", None)
        self._strategist_http = None
        strategist = None
        if key and getattr(config, "OPTIONS_STRATEGIST_SESSION_BUDGET_USD", .25) > 0 and getattr(
            config, "OPTIONS_STRATEGIST_WEEKLY_BUDGET_USD", 1.25,
        ) > 0:
            if supplied_http is None:
                self._strategist_http = httpx.AsyncClient(trust_env=False, follow_redirects=False)
            client = supplied_http if supplied_http is not None else self._strategist_http
            strategist = OpenAIStrategist(client=client, enabled=True, api_key=key)
        self.funnel = OptionsFunnel(
            enabled=True, families=scheduler.options.settings.families, load=self.snapshot.load, clock=clock,
            strategist=strategist, budget=budget,
        )

    def scan_reason(self, nomination) -> str:
        getter = getattr(self.snapshot, "reason", None)
        reason = getter(nomination) if getter is not None else None
        if isinstance(reason, str):
            if reason in _SCAN_REASONS:
                return reason
            if reason.startswith("preview_"):
                return "preview_rejected"
        return "no_validated_idea"

    async def probe(self) -> None:
        await asyncio.gather(
            self._bounded(self.orats.probe_and_latch_tier, "ORATS probe"),
            self._bounded(self._probe_uw, "Unusual Whales probe"),
        )

    async def _probe_uw(self) -> None:
        row = await self.uw.probe()
        record = getattr(self.health, "record_options_health", None)
        if record is None:
            return
        status = "plan_blocked" if "flow" in row.blocked_endpoints else row.status
        state = {
            "ready": HealthState.HEALTHY, "disabled": HealthState.DISABLED, "missing_key": HealthState.DISABLED,
            "unauthorized": HealthState.UNHEALTHY, "plan_blocked": HealthState.PLAN_BLOCKED,
        }.get(status, HealthState.DEGRADED)
        record("unusual_whales", "flow", state, tier=row.quota_class.value, quota_used=row.quota_used,
               quota_limit=row.quota_limit, summary=status)

    @staticmethod
    async def _bounded(action, label: str, *, timeout: float = PROVIDER_TIMEOUT) -> None:
        try:
            async with asyncio.timeout(timeout):
                await action()
        except Exception as exc:
            logger.warning("Options %s incomplete: %s", label, type(exc).__name__)

    async def aclose(self) -> None:
        actions = [self.orats.aclose, self.uw.close]
        if self._strategist_http is not None:
            actions.append(self._strategist_http.aclose)
        await asyncio.gather(*(self._bounded(action, "resource close", timeout=.75) for action in actions))
