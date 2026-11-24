"""Own the optional options desk providers and their lifecycle."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import httpx

from stock_agent.health import HealthState
from stock_agent.options_funnel import OptionsFunnel, StrategistBudget
from stock_agent.options_strategist import OpenAIStrategist
from stock_agent.orats_client import OratsClient, probe_alpaca_opra_entitlement
from stock_agent.uw_client import UnusualWhalesClient

logger = logging.getLogger(__name__)
PROVIDER_TIMEOUT = 10
OPRA_RECHECK = timedelta(minutes=15)
_SCAN_REASONS = frozenset({
    "cheap_vol_earnings_overlap", "earnings_calendar_unavailable", "earnings_overlap",
    "event_outside_entry_window", "event_unconfirmed",
    "finnhub_missing_key", "macro_calendar_unavailable", "macro_release_buffer", "no_verified_setup",
    "orats_disabled", "orats_earnings_unavailable", "orats_event_stale_or_unmatched", "orats_missing_key",
    "orats_surface_stale", "orats_surface_unavailable", "short_vol_brake_unknown", "short_vol_halted",
})
_BRAKE_HALTS = frozenset({"desk_session_loss", "desk_rolling_pause"})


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
        self._ledger, self._clock = scheduler.ledger, clock
        self._config, self._alert = config, scheduler._alert
        self._http = scheduler.http
        self._clock = clock
        self._data_url = getattr(scheduler.broker, "data_url", None)
        self._opra_entitled = False
        self._opra_next_check = None
        self._opra_inflight = False
        self._warned_missing: set[str] = set()
        self.orats = OratsClient(config, http=scheduler.http, health=self.health, store=scheduler.store, now=clock)
        self.uw = UnusualWhalesClient.from_config(config, http=getattr(services, "options_uw_http", None), clock=clock)
        self.context = context_factory(
            config=config, options=lambda: scheduler.options, ledger=scheduler.options_ledger,
            calendar=scheduler.calendar, spot=scheduler._option_spot, clock=clock,
        )
        self.snapshot = snapshot_factory(
            config=config, orats=self.orats, uw=self.uw, options=scheduler.options, ledger=self._ledger,
            prices=scheduler.prices, research_store=scheduler.research_store, clock=clock, http=scheduler.http,
            short_vol_brake=self.short_vol_brake,
        )
        hooks.context = self.context.context
        if hasattr(hooks, "prepare"):
            hooks.prepare = self.context.prepare
        hooks.vol = self.snapshot.options_vol
        hooks.earnings = self.snapshot.earnings
        hooks.stage_of = scheduler._option_family_stage
        if self._data_url is not None:
            hooks.alpaca_option_feed = self.alpaca_feed
            hooks.alpaca_opra_denied = self._alpaca_opra_denied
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

    def _current_brake_snapshot(self, snapshot, now) -> bool:
        if (snapshot is None or snapshot is not self._ledger.last_snapshot() or snapshot.quality != "live"
                or not timedelta(0) <= now - snapshot.as_of <= timedelta(seconds=60)
                or self._ledger.trading_block()):
            return False
        report = self._ledger.last_reconcile()
        return bool(report and report.get("clean") is True and report.get("ok") is True)

    async def short_vol_brake(self, *, now, snapshot) -> bool | None:
        """Read the brake for candidate selection; A/Risk rechecks before any order."""
        try:
            if not self._current_brake_snapshot(snapshot, now):
                return None
            prepared = await self.context.prepare(now)
            current = self._clock()
            if not self._current_brake_snapshot(snapshot, current):
                return None
            context = self.context.context(current, snapshot=snapshot, prepared=prepared, observe=False)
            brake = context.brake
            if context.session_index is None or brake.state.last_observed != context.session_index:
                return None
            reasons = frozenset(brake.reasons)
            if reasons - _BRAKE_HALTS:
                return None
            # Probation-only is a sizing limit, not a halt. A/Risk owns that size check.
            return bool(reasons)
        except Exception as exc:
            logger.debug("Options candidate brake unavailable: %s", type(exc).__name__)
            return None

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
            self._bounded(self._probe_orats, "ORATS probe"),
            self._bounded(self._probe_uw, "Unusual Whales probe"),
            self.refresh_alpaca_feed(),
        )

    def alpaca_feed(self) -> str:
        if self._opra_entitled and self._opra_next_check is not None and self._clock() < self._opra_next_check:
            return "opra"
        return "indicative"

    def _record_alpaca_feed(self, entitled: bool) -> None:
        self._opra_entitled = entitled
        self._opra_next_check = self._clock() + OPRA_RECHECK
        record = getattr(self.health, "record_options_health", None)
        if record is not None:
            record("alpaca", "options_quotes", HealthState.HEALTHY,
                   quote_grade="realtime" if entitled else "indicative",
                   summary="opra_probe_verified" if entitled else "indicative_fallback")

    def _alpaca_opra_denied(self) -> None:
        self._record_alpaca_feed(False)

    async def refresh_alpaca_feed(self) -> None:
        if (self._data_url is None or self._opra_inflight or self._opra_next_check is not None
                and self._clock() < self._opra_next_check):
            return
        self._opra_inflight = True
        try:
            async with asyncio.timeout(7):
                entitled = await probe_alpaca_opra_entitlement(
                    self._http, data_url=self._data_url, probe_symbol=None, now=self._clock, force=True,
                )
        except TimeoutError:
            entitled = False
        finally:
            self._opra_inflight = False
        self._record_alpaca_feed(entitled)

    async def _missing_key(self, provider: str, capability: str, label: str) -> None:
        latch = getattr(self.health, "latch_missing_key", None)
        if latch is not None:
            latch(provider, capability)
        if provider not in self._warned_missing:
            self._warned_missing.add(provider)
            await self._alert(
                "warning", f"{label} credential is not configured",
                "Signals that depend on this provider are unavailable. Equity trading and options exits are unchanged.",
                key=f"options-missing-key:{provider}",
            )

    async def _probe_orats(self) -> None:
        if getattr(self._config, "ORATS_ENABLED", False) is True and not self.orats.enabled:
            await self._missing_key("orats", "tier", "ORATS")
            return
        await self.orats.probe_and_latch_tier()

    async def _probe_uw(self) -> None:
        row = await self.uw.probe()
        if row.status == "missing_key":
            await self._missing_key("unusual_whales", "flow", "Unusual Whales")
            return
        if row.status == "unauthorized" and (latch := getattr(self.health, "latch_rejected_key", None)):
            latch("unusual_whales", "flow")
            return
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
