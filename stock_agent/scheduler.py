import asyncio
import inspect
import logging
import math
import sqlite3
import time as _systime
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from functools import partial
from itertools import islice
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent import broker_epoch, close_trust, config as config_helpers, market_move
from stock_agent.alerts import AlertService
from stock_agent.analyst import Analyst
from stock_agent.asset_registry import AssetRegistry, SymbolRenameEvent
from stock_agent.broker_factory import make_broker
from stock_agent.config import Config, pause_marker_present
from stock_agent.execution import ExecutionEngine
from stock_agent.probe_policy import PROBE_STOP_UNVERIFIED, is_incident_page_key
from stock_agent.fmp_plan import FmpPlanDetector
from stock_agent.fundamentals_service import UNIVERSE_CATALOGUE, FundamentalsService
from stock_agent.heartbeat import HeartbeatClient
from stock_agent.health import ProviderHealthRegistry
from stock_agent.http_safety import DataHttpClient
from stock_agent.journal import JournalAppendStatus
from stock_agent.ledger import JobStatus, NewIntent, filled_thesis_grade
from stock_agent.llm_client import LLMClient
from stock_agent.market_calendar import GateDecision, MarketCalendar, MarketSource, MarketStatus, Session
from stock_agent.news_service import NewsService
from stock_agent.options_book import StructState, import_legacy_options
from stock_agent.options_desk_engine import DeskHooks
from stock_agent.options_ledger_book import boot_options_ledger, build_options_store
from stock_agent.options_desk_schedule import (
    CADENCE, FREEZE_NAME, IDEA_TIMEOUT, MAX_PENDING, MONITOR_TIMEOUT, SCAN_TIMEOUT, SOURCE_ALIASES,
    CapitalLock, DeskSchedule, Nomination, Scan,
)
from stock_agent.options_manager import OptionCandidate, OptionsError, OptionsManager
from stock_agent.options_provider_runtime import PROVIDER_TIMEOUT, OptionsProviderRuntime
from stock_agent.options_settings import resolve_mode
from stock_agent.options_stage_policy import (
    acknowledged_breach_ids,
    apply_certified_loss_holds,
    apply_weekly_stage_decisions,
    release_review_pauses,
)
from stock_agent.performance import DEPOSIT_KINDS, close_session
from stock_agent.price_service import PriceService
from stock_agent.research_gate import ResearchGate
from stock_agent.research_focus import focus_symbols
from stock_agent.research_health import ResearchInputHealth
from stock_agent.research_pipeline import (
    NEWS_LOCK_WAIT_TIMEOUT_SECONDS,
    NEWS_WORK_TIMEOUT_SECONDS,
    JobOutcome,
    OptionIdea,
    ResearchPipeline,
    prescan_runtime_seconds,
)
from stock_agent.research_shadow import run_shadow_research
from stock_agent.research_sources import ResearchSources
from stock_agent.research_store import (
    ResearchStore,
    _record_news_deferral_bound_verified,
    week_key,
)
from stock_agent.risk_manager import (
    DRAWDOWN_STATE_KEY, DrawdownState, RiskControls, RiskManager, TradeKind, update_drawdown,
)
from stock_agent.runtime_status import RuntimeStatus, notify_systemd
from stock_agent.state_boot import build_ledger, prepare_ledger
from stock_agent.state_store import StateUnavailable
from stock_agent.discord_alerts import DiscordReporter
from stock_agent.telegram_alerts import TelegramReporter
from stock_agent.macro_monitor import MacroMonitor
from stock_agent.tipranks_ingest import TipRanksIngestor
from stock_agent.trial_metrics import collect_trial_metrics, install_broker_quote_observer

logger = logging.getLogger(__name__)


def _exc_text(exc: BaseException) -> str:
    """Security S3 on 335cbf1: page text for an IBKR probe-path exception: our own typed
    BrokerError / ExecutionError message, else only the class (and errno) name, never raw
    SDK / OS text. Security S-B4-1: exactly execution._page_reason: controlled text only for an
    ExecutionError or a guard-kind BrokerError with no OSError cause / context, through the
    page filter; anything else is the class name (raw detail: server-only log)."""
    from stock_agent.execution import _page_reason
    return _page_reason(exc)

try:
    ET = ZoneInfo("US/Eastern")
except KeyError:
    ET = ZoneInfo("America/New_York")

try:
    SGT = ZoneInfo("Asia/Singapore")
except KeyError:
    SGT = ZoneInfo("Singapore")

TICK_SECONDS = 30
NEWS_SECONDS = 180
NEWS_JOB_TIMEOUT_SECONDS = NEWS_LOCK_WAIT_TIMEOUT_SECONDS + NEWS_WORK_TIMEOUT_SECONDS + 5
NEWS_MAX_DEFERRAL_SECONDS = 1_500
ANALYSIS_LOCK_JOBS: frozenset[str] = frozenset({
    "live_news",
    "entry_handoff",
    "catchup",
    "market_move_rescan",
    "earnings",
    "prescan",
    "weekly",
    "midweek",
})
MARKET_MOVE_SLOT_SECONDS = 30 * 60
MARKET_MOVE_STATE_KEY = "scheduler.market_move"
MAX_JOB_ATTEMPTS = 3
OPTIONS_RESCAN_STATE_KEY = "options.rescan_requests"
OPTIONS_RESCAN_QUEUED = "queued"
OPTIONS_RESCAN_ALREADY_QUEUED = "already_queued"
OPTIONS_RESCAN_OUTSIDE_WINDOW = "outside_options_window"
OPTIONS_RESCAN_NO_MANAGER = "no_options_manager"
EXECUTION_DRAIN_SECONDS = 70
SHUTDOWN_DRAIN_SECONDS = 75


@dataclass(frozen=True)
class _PrescanLaunch:
    session: Session
    deadline: tuple[float, datetime]


class _DeferralLegState(str, Enum):
    PENDING = "PENDING"
    NO_BYTES = "NO_BYTES"
    UNKNOWN = "UNKNOWN"
    CONFIRMED = "CONFIRMED"


@dataclass
class _NewsDeferral:
    day_key: str
    first_window: str
    started_mono: float
    started_at: datetime
    persisted_deferred_s: float | None = None
    decision_state: _DeferralLegState = _DeferralLegState.PENDING
    decision_seq: int | None = None
    decision_warned: bool = False
    deferral_state: _DeferralLegState = _DeferralLegState.PENDING
    deferral_seq: int | None = None
    deferral_warned: bool = False
    bound_published: bool = False
    bound_latched: bool = False


def _same_finite_bound(val: object, expected: float) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    if not (math.isfinite(expected) and expected >= 0.0):
        return False
    if isinstance(val, float):
        return math.isfinite(val) and val >= 0.0 and val == expected
    return val >= 0 and val == expected


def _matches_deferral_decision_record(rec: object, ep_window: str, persisted_s: float) -> bool:
    if not isinstance(rec, dict):
        return False
    if (
        rec.get("kind") != "decision"
        or rec.get("event") != "job_finished"
        or rec.get("job") != "live_news_deferral"
        or rec.get("window_key") != ep_window
        or rec.get("status") != JobStatus.FAILED.value
    ):
        return False
    intent_ids = rec.get("intent_ids")
    if not isinstance(intent_ids, list) or len(intent_ids) != 0:
        return False
    detail = rec.get("detail")
    if not isinstance(detail, dict) or set(detail.keys()) != {"reason", "deferred_s"}:
        return False
    if detail.get("reason") != "deferral_bound_exceeded":
        return False
    return _same_finite_bound(detail.get("deferred_s"), persisted_s)


def _matches_deferral_bound_record(rec: object, ep_window: str, persisted_s: float) -> bool:
    if not isinstance(rec, dict) or "detail" in rec:
        return False
    if (
        rec.get("kind") != "research.news_deferral"
        or rec.get("status") != "bound_exceeded"
        or rec.get("reason") != "deferral_bound_exceeded"
        or rec.get("window_key") != ep_window
    ):
        return False
    return _same_finite_bound(rec.get("deferred_s"), persisted_s)


DRAWDOWN_CLOSE_CAUSES = {
    "close_clock_unverified": "The broker clock did not confirm the scheduled session had closed",
    "close_equity_unverified": "The broker account equity could not be verified",
    "close_snapshot_nonpositive": "The broker account equity was not positive",
    "close_snapshot_preclose": "The account snapshot was taken before the scheduled close",
    "close_snapshot_stale": "The account snapshot was not fresh enough",
    "close_trading_block": "A ledger trading block was still in force",
    "close_unpriced_stock": "One or more stock prices could not be verified",
    "close_option_marks_crossed": "The broker reported inconsistent prices for the legs of an option spread",
    "close_option_underlying_unpriced": "A reliable underlying price was unavailable for an unpriced option",
    "close_option_mark_inconsistent": "The broker reported a value for an option whose price could not be verified",
    "close_option_near_money": "A missing short-option price was too close to its strike to value safely",
    "close_option_pairing_ambiguous": "An unpriced option leg could not be paired with a single spread partner",
    "close_option_credit_vertical": "An unpriced or crossed leg belongs to a credit spread, which cannot be bounded safely",
    "close_option_mark_missing": "The broker did not report a market value needed to value an option position",
    "close_option_unparseable": "An option position symbol could not be parsed",
    "close_option_adjusted_contract": "An unpriced short option may have a non-standard contract multiplier",
    "close_haircut_nonpositive": "Account equity was not positive after the conservative option adjustment",
    "close_snapshot_quality_unknown": "The account snapshot had an unrecognised quality label",
    "close_snapshot_indicative": "The snapshot was indicative without a verified option-only cause",
    "close_mark_not_recorded": "The account equity mark did not persist",
    "previous_session_unverified": "The previous trading session could not be confirmed",
    "drawdown_record_invalid": "The saved drawdown record could not be read or validated",
    "drawdown_close_invalid": "The close or its external cash flows could not be used to update drawdown",
    "close_risk_input_unverified": "A separate closing risk check did not have usable inputs",
}

DRAWDOWN_CLOSE_ERRORS = {
    "TimeoutError": "The closing check timed out",
    "ReconcileError": "The broker account could not be reconciled",
    "StateUnavailable": "The required local risk state could not be read",
    "OperationalError": "The local database was unavailable during the closing check",
}


def _now_et() -> datetime:
    return datetime.now(ET)


QUOTE_FEED_PROBE_SYMBOL = "SPY"
QUOTE_FEED_PROBE_TTL_S = 60.0


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _options_recovery_line(scheduler) -> str | None:
    provider = getattr(scheduler, "_desk_provider", None)
    get_line = getattr(getattr(provider, "context", None), "last_recovery_line", None)
    if get_line is None:
        return None
    prefix = "session close missed, gap booked on "
    try:
        line = get_line()
        if isinstance(line, str) and line.startswith(prefix):
            stamp = line.removeprefix(prefix)
            if len(stamp) == 10 and date.fromisoformat(stamp).isoformat() == stamp:
                return line
    except Exception as exc:
        logger.debug("Desk close recovery note unavailable: %s", type(exc).__name__)
    return None


def _incident_episode_reset(alerts: Any, key: str) -> None:
    """Lead M4c (B10): the producer observed its condition clear: end that key's in-process
    reminder episode now (synchronous, in call order with raises). Never raises into the
    scheduler; a failed reset force-breaks the episode (the next raise pages in full) and
    sets a fixed degraded cause. A no-op unless ``alerts`` is an AlertService."""
    if not isinstance(alerts, AlertService):
        return
    try:
        alerts.incidents.reset_episode(key)
    except Exception as exc:  # noqa: BLE001 - never silent: fail toward sending
        logger.error("Incident episode reset for %s failed: %s", key, type(exc).__name__)
        try:
            alerts.incidents.reset_failed(key)
        except Exception:  # noqa: BLE001
            logger.exception("Incident episode reset fallback failed")


class StockAgentScheduler:
    def __init__(self, config: Config | None = None, *, services: SimpleNamespace | None = None):
        self.config = config if config is not None else Config()
        def service(name, factory):
            supplied = getattr(services, name, None)
            return supplied if supplied is not None else factory()

        self.broker = service("broker", lambda: make_broker(self.config, engine=True))   # the one re-arm consumer
        self.ledger = service("ledger", lambda: build_ledger(
            self.config.DATA_DIR, broker=self.broker, alert=self._queue_ledger_alert, clock=_now_utc,
        ))
        self.store = self.ledger.store
        self.journal = self.ledger.journal
        self.discord = service("discord", lambda: DiscordReporter(self.config))
        self.telegram = service("telegram", lambda: TelegramReporter(self.config))
        self.alerts = service("alerts", lambda: AlertService(
            self.config, discord=self.discord, telegram=self.telegram, journal=self.journal, clock=_now_utc,
        ))
        if isinstance(self.alerts, AlertService):
            # lead R-G3 (B11): the bot runs under the exclusive agent.lock taken in __main__
            # before this scheduler exists: it is one of the TWO incident delivery owners
            self.alerts.claim_incident_owner()
        if isinstance(self.alerts, AlertService) and hasattr(self.ledger, "set_exit_fill_handler"):
            self.ledger.set_exit_fill_handler(self.alerts.alert_stop_filled)   # REQ-061: stop fills -> #trades
        self.heartbeat = service("heartbeat", lambda: HeartbeatClient(self.config, clock=_now_utc))
        self.http = service("http", lambda: DataHttpClient(self.config))
        self.risk = service("risk", lambda: RiskManager(self.config))
        self.calendar = service("calendar", lambda: MarketCalendar(
            self.broker, self.config.DATA_DIR / "market-calendar.json", namespace=self.config.MODE,
            now=_now_utc,
        ))
        if self._session_broker():
            self.ledger.next_session = self.calendar.next_session
        self.health = service("health", lambda: ProviderHealthRegistry(
            self.config, store=self.store, defer_load=True, now=_now_utc,
            on_transition=self._health_transition,
            active_broker=self._broker_health_name(), broker_configured=True if self._session_broker() else None,
        ))
        self.assets = service("assets", lambda: AssetRegistry(
            self.http, config=self.config, store=self.store, report=self._provider_health, now=_now_utc,
            on_rename=self._on_asset_rename, defer_load=True,
        ))
        self.fmp_plan = service("fmp_plan", lambda: FmpPlanDetector(
            self.http, config=self.config, health=self.health, now=_now_utc,
        ))
        self.prices = service("prices", lambda: PriceService(
            self.http, config=self.config, store=self.store, calendar=self.calendar,
            assets=self.assets, report=self._provider_health, now=_now_utc, fmp_plan=self.fmp_plan,
        ))
        self.price_service = self.prices
        self.market_move_vix = getattr(services, "market_move_vix", None)
        self.health_registry = self.health
        self._universe_symbols: tuple[str, ...] = ()
        self._baseline_universe_symbols: tuple[str, ...] = ()
        self._baseline_universe_at: datetime | None = None
        self._tipranks_universe_symbols: tuple[str, ...] = ()
        self.fundamentals = service("fundamentals", lambda: FundamentalsService(
            self.http, config=self.config, health=self.health, assets=self.assets, prices=self.prices,
            focus_symbols=self._pollable_focus, now=_now_utc, universe_size=self.config.UNIVERSE_SIZE,
            fmp_plan=self.fmp_plan,
        ))
        self.news = service("news", self._build_news_service)
        self.research_store = service("research_store", lambda: ResearchStore(self.store, self.config))
        self.llm = service("llm", lambda: LLMClient(
            self.config, spend=self.research_store, on_failure=self._on_research_failure, now=_now_utc,
            health=self.health,
        ))
        self.analyst = service("analyst", lambda: Analyst(self.llm))
        self.tipranks = service("tipranks", lambda: TipRanksIngestor(self.config, health=self.health))
        self.research_sources = service("research_sources", lambda: ResearchSources(
            self.prices, self.news, list_universe=self._list_universe, fetch_company=self.fundamentals.fetch_company,
            cached_company=getattr(self.fundamentals, "cached_company", None),
            fetch_releases=self.fundamentals.fetch_releases, asset_for=self.assets.get_asset_meta, health=self.health,
            tipranks=self.tipranks, baseline_due=self._baseline_universe_due,
            held_symbols=lambda: tuple(
                m.symbol for m in self.ledger.all_open_meta() if m.asset_class == "us_equity"
            ),
        ))
        self.research_health = service("research_health", lambda: ResearchInputHealth(
            self.ledger, self.llm, quote_ok=self.research_sources.quote_ok, news_ok=self.research_sources.news_ok,
            research_store=self.research_store,
        ))
        self.research_gate = service("research_gate", lambda: ResearchGate(
            self.ledger, self.research_health, self.config,
        ))
        self.research = service("research", lambda: ResearchPipeline(
            self.config, self.ledger, self.calendar, self.analyst, self.research_store,
            self.research_sources, self.research_gate, clock=_now_utc, focus=self._pollable_focus,
            daily_focus=self._daily_focus, alerts=self.alerts,
            shutting_down=lambda: self._shutdown,
        ))
        if isinstance(self.research, ResearchPipeline) and self.research._shutting_down is None:
            self.research._shutting_down = lambda: self._shutdown
        self.capital_lock = CapitalLock() if self._desk_enabled() else asyncio.Lock()
        self._asset_lock = asyncio.Lock()
        self.engine = service("engine", lambda: ExecutionEngine(
            self.broker, self.ledger, self.risk, self.calendar, self.prices, alert=self._alert,
            bars=self._stop_bars, controls=self._risk_controls, margin_controls=self._margin_controls,
            market_gate=self.market_gate, config=self.config, now=_now_utc,
            capital_lock=self.capital_lock, research_gate=self.research_gate,
            research_refresh=getattr(self.research_sources, "refresh_entry_inputs", None), notifier=self.alerts,
        ))
        # OPTIONS_DESK_LEDGER off: the plain KvOptionsStore, nothing registered (691e98a behaviour)
        self.options_ledger = None
        supplied_store = getattr(services, "options_store", None)
        if supplied_store is not None:
            self.options_store = supplied_store
        else:
            self.options_store, self.options_ledger = build_options_store(self.store, self.config, clock=_now_utc)
        desk_hooks = None
        if self._desk_enabled() and getattr(self.config, "OPTIONS_ENGINE_V2", False) is True:
            desk_hooks = DeskHooks(context=lambda now: None)
        self.options = service("options", lambda: OptionsManager(
            broker=self.broker, store=self.options_store, gate=self.research_gate, risk=self.risk,
            snapshot=self._options_snapshot, calendar=self.calendar, market_gate=self._option_order_gate,
            spot=self._option_spot, cover_short=getattr(self.engine, "cover_short", None),
            universe=self._option_universe, risk_controls=self._risk_controls, journal=self.journal,
            alerts=self.alerts, config=self.config, now=_now_utc,
            capital_lock=self.capital_lock, defer_load=True, desk=desk_hooks,
            research_refresh=getattr(self.research_sources, "refresh_entry_inputs", None),
        ))
        if isinstance(self.engine, ExecutionEngine):
            self.engine.options = self.options
            if self._desk_enabled():
                self.engine.on_stock_fill = self._queue_desk_stress
        self._desk_schedule = DeskSchedule(self.ledger) if self._desk_enabled() else None
        self._desk_ideas = getattr(services, "options_desk_ideas", None)
        self._desk_provider = OptionsProviderRuntime(self, services, desk_hooks, clock=_now_utc) if desk_hooks else None
        if self._desk_provider is not None and self._desk_ideas is None:
            self._desk_ideas = self._desk_provider.funnel.ideas
        self._desk_freeze_read_at: datetime | None = None
        self._desk_stress_requested = False
        self._desk_stock_quantities: tuple[tuple[str, Decimal], ...] | None = None
        self.runtime = service("runtime", lambda: RuntimeStatus.for_data_dir(self.config.DATA_DIR))
        self.pause_file: Path = service("pause_file", lambda: self.config.DATA_DIR / "pause-trading")
        self._stop_event = asyncio.Event()
        self._trial_metrics_cache: tuple[tuple[str, bool, bool], datetime, dict] | None = None
        install_broker_quote_observer(
            self.broker, store=self.store, config=self.config, calendar=self.calendar, clock=_now_utc,
        )
        if isinstance(self.runtime, RuntimeStatus):
            self.runtime.trial_metrics_provider = self._runtime_trial_metrics
        self._normalised = False
        self._engine_resumed = False
        self._state_ready = False
        self._reconciled = False
        self._reconciled_broker_generation: int | None = None
        self._broker_epoch_generation: int | None = None
        self._stock_broker_generation: int | None = None
        self._recovered_orders_generation: int | None = None
        self._probe_monitor_generation: int | None = None   # risk R1: last generation stop-rechecked
        self._probe_monitor_at: float | None = None          # risk (c): monotonic time of the last re-check
        self._probe_monitor_mark: object = None              # risk (c): broker event mark at that re-check
        self._broker_recovery_task: asyncio.Task | None = None
        self._broker_recovery_generation: int | None = None
        self._broker_session_notice: str | None = None
        self._stock_data_notice = False
        self._quote_feed_probe: tuple[datetime, str | None] | None = None  # (checked at, block reason)
        self._quote_feed_notice = False
        self._broker_protection_key: tuple[int, date] | None = None
        self._broker_entry_generation: ContextVar[int | None] = ContextVar("broker_entry_generation", default=None)
        self._needs_rebuild = False
        self._last_news_at: datetime | None = None
        self._last_regime_at: datetime | None = None
        self._news_deferral: _NewsDeferral | None = None
        self._last_reconcile_at: datetime | None = None
        self._last_close_report = None
        self._job_tasks: dict[str, asyncio.Task] = {}
        self._order_task: asyncio.Task | None = None
        self._options_task: asyncio.Task | None = None
        self._telemetry_task: asyncio.Task | None = None
        self._last_issue: dict[str, datetime] = {}
        self._missed_close_notices: set[str] = set()
        self._pending_ledger_alerts: set[asyncio.Task] = set()
        self.macro = service("macro", lambda: MacroMonitor(
            self.config, prices=self.prices, store=self.store, defer_load=True,
            alert=self._alert, report=self._provider_health, now=_now_utc,
        ))
        self._shutdown = False
        self._last_monitor_time: datetime | None = None
        self._daily_summary_sent_today: str | None = None
        self._daily_prescan_done_today: str | None = None
        self._midweek_analysis_done_this_week: str | None = None
        self._earnings_check_done_today: str | None = None
        self._macro_check_done_today: str | None = None
        self._morning_brief_done_today: str | None = None
        self._options_scan_done_today: str | None = None
    def shutdown(self):
        if not self._shutdown:
            logger.info("Shutdown requested")
            self._shutdown = True
            self._news_deferral = None
            self._stop_event.set()

    async def _alert(self, severity: str, title: str, body: str, *, key: str | None = None,
                     incident: Any = None):
        now = _now_utc()
        # risk on B6 (4): a probe-stop / probe-hold / all-writes-hold page is never throttled
        # here by key and records no throttle state (the alert service dedupes it by its full
        # identity, only after an exactly-True delivery)
        family = is_incident_page_key(key)
        if not family:
            if key and key in self._last_issue and now - self._last_issue[key] < timedelta(minutes=30):
                return
            if key:
                self._last_issue[key] = now
        if self.alerts is not None:
            try:
                routing = {"channel_key": "announcements"} if (
                    isinstance(self.alerts, AlertService) and key
                    and (key == "normalise-plan" or key.startswith("market-move-rescan:"))
                ) else {}
                if isinstance(self.alerts, AlertService) and key and key.startswith("trusted-close-missed:"):
                    routing["dedupe_window_sec"] = 48 * 3600
                if isinstance(self.alerts, AlertService) and family:
                    routing["incident"] = incident
                result = self.alerts.alert(severity, title, body, key=key, **routing)
                if inspect.isawaitable(result):
                    async with asyncio.timeout(2):
                        await result
            except Exception:
                logger.warning("Could not queue alert: %s", title)
        else:
            logger.log(logging.WARNING if severity != "info" else logging.INFO, "%s: %s", title, body)

    def _wire_broker_alerts(self) -> None:
        """T1/T4: the IBKR session's own alerts (orders DB, rollback, markers) reach the
        alert service instead of the log only."""
        session = getattr(self.broker, "session", None)
        if session is not None and hasattr(session, "alert") and session.alert is None:
            session.alert = lambda severity, title, body, key: self._queue_ledger_alert(
                severity, title, body, key=key)

    def _queue_ledger_alert(self, severity: str, title: str, body: str, *, key: str | None = None) -> None:
        if isinstance(self.alerts, AlertService):
            self.alerts.alert(severity, title, body, key=key)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("Ledger alert outside scheduler loop: %s", title)
            return
        task = loop.create_task(self._alert(severity, title, body, key=key))
        self._pending_ledger_alerts.add(task)
        task.add_done_callback(self._pending_ledger_alerts.discard)

    async def _report_exception(self, where: str, exc: Exception, *, critical: bool = False) -> None:
        if isinstance(self.alerts, AlertService):
            self.alerts.alert_unhandled_exception(where, type(exc).__name__, critical=critical)
        else:
            await self._alert("critical" if critical else "warning", f"{where} failed", type(exc).__name__,
                              key=f"exception:{where}")

    def _entries_enabled(self) -> bool:
        return not self._entry_safety_locks()

    def _runtime_trial_metrics(self) -> dict | None:
        now = _now_utc()
        cache_key = (now.astimezone(ET).date().isoformat(), bool(self._state_ready), bool(self._reconciled))
        cached = getattr(self, "_trial_metrics_cache", None)
        if (
            isinstance(cached, tuple)
            and len(cached) == 3
            and cached[0] == cache_key
            and timedelta() <= now - cached[1] < timedelta(seconds=60)
        ):
            return cached[2]
        try:
            snap = self.ledger.last_snapshot() if self.ledger is not None else None
            options_store = getattr(self, "options_store", None) or getattr(getattr(self, "options", None), "store", None)
            metrics = collect_trial_metrics(
                store=getattr(self, "store", None),
                ledger=getattr(self, "ledger", None),
                journal=getattr(self, "journal", None),
                snapshot=snap,
                options_store=options_store,
                price_service=getattr(self, "prices", None),
                config=getattr(self, "config", None),
                calendar=getattr(self, "calendar", None),
                as_of=now,
            )
            self._trial_metrics_cache = (cache_key, now, metrics)
            return metrics
        except Exception:
            logger.debug("Runtime trial metrics collection skipped", exc_info=True)
            return None

    def _entry_pause_now(self) -> str | None:
        """Risk (final gate): the current entry safety state, synchronously, for the
        adapter's post-consume probe check (opening writes only)."""
        try:
            locks = self._entry_safety_locks()
        except Exception as e:  # noqa: BLE001 - unknown = paused
            return f"entry safety state unreadable ({type(e).__name__})"
        return "; ".join(reason for reason, _ in locks.values()) or None

    def _entry_safety_locks(self) -> dict[str, tuple[str, str]]:
        if self._shutdown:
            return {"shutdown": ("service shutdown", "the service restarts and reaches readiness")}
        locks = {}
        if self._session_broker() and (reason := self._broker_session_block(require_app_sync=True)):
            locks["broker_session"] = (reason, "the broker restores writable access and reconciliation is clean")
        if not self._normalised:
            locks["first_run_normalise"] = (
                "first-run account cleanup incomplete",
                "the bot finishes corrective orders, verifies broker no-shorting and reconciles cleanly",
            )
        if not self._reconciled:
            locks["broker_reconcile"] = (
                "broker reconciliation not clean",
                "a fresh read of the account, positions, orders and activities resolves the discrepancies",
            )
        if self._manually_paused():
            locks["operator_pause"] = (
                "operator entry pause",
                "every active pause-trading file is removed and any configured pause is turned off",
            )
        try:
            if block := self.ledger.trading_block():
                locks["ledger_trading_block"] = (
                    f"ledger trading block: {block}",
                    "a clean broker reconcile or rebuild clears the ledger block",
                )
            drawdown = self._drawdown_state()
            if drawdown.paused:
                locks["drawdown_pause"] = (
                    "rolling drawdown halt",
                    self._drawdown_release_condition(drawdown),
                )
        except (ValueError, StateUnavailable, OptionsError, sqlite3.Error):
            locks["risk_state_unavailable"] = (
                "required ledger or risk state unavailable",
                "the risk state is readable and valid and the broker reconciles cleanly",
            )
        return locks

    def get_entry_locks(self) -> list[dict[str, str]]:
        locks = self._entry_safety_locks()
        try:
            status = getattr(self.health, "status", None)
            news = status("news", "poll") if status is not None else None
            if news is not None and news.state in {"unhealthy", "plan_blocked", "disabled"}:
                locks["news_health"] = (
                    "required news coverage unavailable",
                    "a successful fresh news poll covers the candidate",
                )
            check_llm = getattr(self.llm, "is_healthy", None)
            if check_llm is not None and not check_llm():
                locks["llm_health"] = (
                    "no usable configured model route",
                    "at least one valid model route recovers or its cooldown ends",
                )
            snapshot = self.ledger.last_snapshot()
            flags = getattr(snapshot, "account_flags", {})
            if any(flags.get(flag) is True for flag in ("account_blocked", "trading_blocked", "trade_suspended_by_user")):
                locks["broker_account_block"] = (
                    "broker account has a trading restriction",
                    "the broker removes the restriction and a fresh account reconcile confirms it",
                )
            account_status = flags.get("status")
            if account_status and str(account_status).lower() != "active":
                locks["broker_account_inactive"] = (
                    "broker account is not active",
                    "the broker reports ACTIVE on a fresh account reconcile",
                )
            if snapshot is not None and abs(_now_utc() - snapshot.as_of) <= timedelta(seconds=120):
                margin = self.risk.margin_status(snapshot)
                target = Decimal(str(self.config.MARGIN_MIN_EXCESS_PCT))
                if margin is not None and margin.margin_call:
                    locks["margin_call"] = (
                        "broker reports a margin call",
                        "a fresh broker reconcile confirms the margin call is cleared",
                    )
                if margin is not None and margin.excess_pct < target:
                    locks["margin_buffer"] = (
                        f"margin excess {margin.excess_pct:.1%} is below the entry minimum {target:.0%}",
                        f"a fresh broker book and projected order both meet the {target:.0%} margin buffer",
                    )
                unpriced = [holding.symbol for holding in snapshot.holdings
                            if holding.qty and (not holding.price_ok or holding.price is None or holding.price <= 0)]
                if unpriced:
                    locks["unpriced_stock"] = (
                        f"stock price missing or invalid for {', '.join(unpriced)}",
                        "a fresh broker reconcile supplies a valid mark or confirms the position is closed",
                    )
        except (ValueError, StateUnavailable, OptionsError, sqlite3.Error):
            locks.setdefault("risk_state_unavailable", (
                "entry health could not be verified", "health state is readable and required inputs are healthy",
            ))
        return [{"code": code, "lock": label, "clears_when": clears} for code, (label, clears) in locks.items()]

    async def _alert_entry_locks(self) -> None:
        locks = [lock for lock in self.get_entry_locks() if lock["code"] != "shutdown"]
        if not locks:
            return
        notify = getattr(self.alerts, "alert_entries_locked", None)
        if notify is not None:
            try:
                notify(locks, session_date=_now_et().date())
                return
            except Exception:
                logger.warning("Could not queue structured entry-lock alert")
        for lock in locks:
            await self._alert("warning", f"Entries locked: {lock['lock']}",
                              f"Clears when {lock['clears_when']}.", key=f"entry-lock:{lock['code']}")

    def _risk_controls(self) -> RiskControls:
        commitments = getattr(self.options, "risk_commitments", None)
        return RiskControls(pause_new_buys=self._manually_paused(),
                            drawdown=self._drawdown_state(),
                            option_commitments=commitments() if commitments is not None else ())

    def _margin_controls(self, snapshot) -> RiskControls:
        convictions = {}
        for holding in snapshot.holdings:
            if holding.qty <= 0:
                continue
            thesis = self.ledger.current_thesis(
                holding.symbol, max_age=timedelta(hours=self.config.RESEARCH_THESIS_MAX_AGE_H),
            )
            if (thesis is None or not thesis.actionable) and holding.meta is not None:
                thesis = self.ledger.last_filled_thesis(holding.meta.position_id)
            if thesis is not None and thesis.actionable:
                owner_grade = (thesis.payload.get("adjustment_reason") == "owner_directive"
                               or "owner_directive_added" in thesis.payload)
                grade = filled_thesis_grade(thesis) if owner_grade else thesis.payload.get("effective_conviction")
                if type(grade) is int and 1 <= grade <= 10:
                    convictions[holding.symbol] = grade
        commitments = getattr(self.options, "risk_commitments", None)
        return RiskControls(
            option_commitments=commitments() if commitments is not None else (),
            holding_convictions=convictions,
        )

    async def _evaluate_margin_guard(self, snapshot, now: datetime, *, at_close: bool = False) -> None:
        try:
            await self._queue_margin_trim(snapshot, now, at_close=at_close)
        except Exception as exc:
            # Margin-state failure must not prevent stops or first-run repairs.
            await self._report_exception("Margin guard", exc, critical=True)

    async def _queue_margin_trim(self, snapshot, now: datetime, *, at_close: bool) -> None:
        # Reconciliation can mark the book indicative solely due to an
        # unrelated instrument mark. The guard uses broker account figures;
        # the planner independently excludes unpriced stock from its sells.
        if snapshot is None or abs(_now_utc() - snapshot.as_of) > timedelta(seconds=120):
            return
        status = self.risk.margin_status(snapshot)
        if status is None:
            return
        key = "a13.margin_trim_episode"
        record = self.ledger.risk_state_get(key, {})
        episode = record.get("opened_at")
        target = Decimal(str(self.config.MARGIN_MIN_EXCESS_PCT))
        if status.excess_pct >= target and not status.margin_call:
            if episode:
                self.ledger.risk_state_set(key, {})
            return
        if not episode and not status.needs_trim:
            return
        if not episode:
            episode = snapshot.as_of.isoformat()
            self.ledger.risk_state_set(key, {"opened_at": episode})

        session = self.calendar.next_session(now.date()) if at_close else self.calendar.session_on(now.date())
        queued = False
        self.ledger.expire_intents(_now_utc())
        existing = self.ledger.list_intents(origin="margin_buffer")
        latest_execution = max(
            (row.updated_at or row.created_at for row in existing if row.broker_order_id),
            default=None,
        )
        if (session is not None and not self.ledger.trading_block()
                and (latest_execution is None or snapshot.as_of > latest_execution)
                and not any(not row.terminal for row in existing)):
            plans = self.risk.plan_margin_trim(snapshot, controls=self._margin_controls(snapshot), force=True)
            for plan in plans:
                if plan.kind is not TradeKind.SELL or not (holding := snapshot.holding(plan.symbol)):
                    continue
                # One live leg at a time. With unchanged holdings, avoid
                # hammering a failed order during the same five-minute bucket.
                slot = int(max(now, session.opens_at).timestamp()) // 300
                event = f"{episode}:{session.date}:{holding.qty}:{slot}"
                intents = self._trim_intents(
                    snapshot, (plan,), "margin_buffer", event, session, eligible_at=None if at_close else now,
                    margin_episode=episode,
                )
                if not intents or any(row.dedupe_key == intents[0].dedupe_key for row in existing):
                    break
                self.ledger.enqueue_intents(intents, job="margin_guard")
                if not at_close:
                    self._last_monitor_time = None
                queued = True
                break
        minimum = f"{target:.0%}"
        context = "Broker reports a margin call. " if status.margin_call else ""
        when = "the next regular open plus five minutes" if at_close else "the current session"
        action = (f"A trim is queued for {when}, subject to revalidation." if queued else
                  "The guard will re-evaluate and queue eligible shares; any pending trim is left in place.")
        await self._alert(
            "critical", "Margin buffer breached",
            f"{context}Margin excess is {status.excess_pct:.1%} of equity. {action} "
            f"The trim episode clears at or above the required {minimum} buffer once any margin call clears.",
            key=f"margin-buffer:{episode}",
        )

    def _drawdown_state(self) -> DrawdownState:
        return DrawdownState.from_record(self.ledger.risk_state_get(DRAWDOWN_STATE_KEY), config=self.config)

    def _drawdown_release_condition(self, state: DrawdownState) -> str:
        remaining = state.pause_sessions_remaining(self.config)
        label = "close is" if remaining == 1 else "closes are"
        pct = self.config.DRAWDOWN_THROTTLE_PCT
        recovery = self.config.DRAWDOWN_RECOVERY_SESSIONS
        return (
            f"{remaining} more trusted session {label} recorded, or rolling drawdown stays below "
            f"{pct:.0%} for {recovery} consecutive trusted closes; a fresh breach at expiry can start a new pause"
        )

    def _pause_witness_paths(self) -> list[Path]:
        """Lead scope ruling (2b): every pause-marker path _manually_paused reads, as data for
        the adapter's sink-time witness (lstat only, under the write flock)."""
        paths = [Path(self.pause_file)]
        if isinstance(self.runtime, RuntimeStatus):
            paths.append(self.runtime.path.with_name("pause-trading"))
        if getattr(self.config, "is_trading_paused", None) is not None:
            from stock_agent.config import _candidate_data_dirs

            paths += [base / "PAUSED" for base in _candidate_data_dirs(Path(self.config.DATA_DIR))]
        return paths

    def _pause_witness_flags(self) -> tuple[str, ...]:
        flags = ["STOCK_TRADING_PAUSED"]
        if getattr(self.config, "is_trading_paused", None) is not None:
            flags.append("RISK_PAUSE_NEW_BUYS")
        return tuple(flags)

    def _manually_paused(self) -> bool:
        from stock_agent.stage2_pause import hold_reason

        if getattr(self.config, "BROKER", None) == "ibkr" and hold_reason(
                Path(self.config.DATA_DIR), getattr(self.config, "IBKR_ENTRY_STAGE", "1")):
            return True
        if pause_marker_present(self.pause_file) or getattr(self.config, "STOCK_TRADING_PAUSED", False):
            return True        # security S3: symlink / OSError / non-regular = paused (openings only)
        if isinstance(self.runtime, RuntimeStatus) and pause_marker_present(
                self.runtime.path.with_name("pause-trading")):
            return True
        configured = getattr(self.config, "is_trading_paused", None)
        return bool(configured is not None and configured(self.config.DATA_DIR))

    async def _on_research_failure(self, error) -> None:
        await self._alert("warning", "Research provider unavailable", f"{error.provider}: {error.kind}",
                          key=f"research-provider:{error.provider}:{error.kind}")

    def _provider_health(self, provider: str, capability: str, ok: bool, error: str | None) -> None:
        report = getattr(self.health, "report", None)
        if report is not None:
            report(provider, capability, ok, error)

    def _health_transition(self, status, previous) -> None:
        if self._session_broker() and (status.provider, status.capability) == (self._broker_health_name(), "broker"):
            return  # Generic data alerts incorrectly promise exits still work.
        handler = getattr(self.alerts, "handle_health_transition", None)
        if handler is not None:
            handler(status, previous)

    async def _on_asset_rename(self, event: SymbolRenameEvent) -> None:
        self.ledger.register_symbol_alias(event.old_symbol, event.new_symbol, source="asset_registry",
                                          effective=event.process_date)
        await self._alert(
            "warning", "Broker confirmed a symbol change",
            f"{event.old_symbol} now trades as {event.new_symbol}; a fresh thesis is needed for new entries.",
            key=f"symbol-rename:{event.old_symbol}:{event.new_symbol}:{event.process_date}",
        )

    def _tracked_symbols(self) -> tuple[str, ...]:
        current = self.ledger.last_snapshot()
        held = (position.symbol for position in current.holdings) if current else ()
        catalogue = tuple(s for symbols in UNIVERSE_CATALOGUE.values() for s in symbols)
        # Only the selected TipRanks slice (already inside _universe_symbols) is tracked; never raw CSV rows.
        return tuple(dict.fromkeys([
            *held, *self._pollable_focus(), *self.config.PRIORITY_SYMBOLS,
            *self._universe_symbols, *self._baseline_universe_symbols, *catalogue,
        ]))

    def _resolve_symbols(self, symbols) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            resolved for symbol in symbols if (resolved := self.assets.resolve_symbol(symbol))
        ))

    def _pollable_focus(self, *, now: datetime | None = None) -> tuple[str, ...]:
        return self._resolve_symbols(focus_symbols(now=now or _now_utc(), cadence="live"))

    def _daily_focus(self, *, now: datetime | None = None) -> tuple[str, ...]:
        return self._resolve_symbols(focus_symbols(now=now or _now_utc(), cadence="daily"))

    def _build_news_service(self) -> NewsService:
        return NewsService(
            self.http, config=self.config, store=self.store, defer_load=True, health=self.health,
            assets=self.assets, enable_sec_filings=bool(getattr(self.config, "SEC_USER_AGENT", "")),
            now=_now_utc, fmp_plan=self.fmp_plan,
        )

    async def _refresh_assets(self, *, force: bool = False):
        if isinstance(self.assets, AssetRegistry) and not (
            self.config.ALPACA_API_KEY and self.config.ALPACA_SECRET_KEY
        ):
            if self._session_broker():
                await self._notify_stock_data_gap()
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "assets_credentials_missing"})
        async with self._asset_lock:
            symbols = (*self._tracked_symbols(), *(m.symbol for m in self.ledger.all_open_meta()
                                                   if m.asset_class == "us_equity"))
            await self.assets.refresh(tuple(dict.fromkeys(symbols)), force=force)
        if not self.assets.active_symbols() or (self._session_broker() and not self._stock_research_data_ready()):
            if self._session_broker():
                await self._notify_stock_data_gap()
            return JobOutcome(JobStatus.FAILED, detail={"reason": "active_assets_unavailable"})
        self._stock_data_notice = False
        return None

    def _stock_research_data_ready(self) -> bool:
        """Phase-one universe coverage uses the existing stock research source."""
        if not isinstance(self.assets, AssetRegistry):
            return True
        if not (self.config.ALPACA_API_KEY and self.config.ALPACA_SECRET_KEY):
            return False
        status = getattr(self.health, "status", None)
        return status is not None and getattr(status("alpaca", "assets"), "state", None) == "healthy"

    async def _stock_quote_feed_block(self) -> str | None:
        """BROKER=ibkr keeps the existing PriceService (Alpaca) stock quotes for cutover, so a
        new stock buy first needs proof that feed is live now: one order-sizing quote for
        QUOTE_FEED_PROBE_SYMBOL, fresh and from regular hours, checked at most once per
        QUOTE_FEED_PROBE_TTL_S. No proof (no service, error, missing or stale) refuses the
        entry with a reason and one alert; exits and stops never consult it."""
        now = _now_utc()
        cached = self._quote_feed_probe
        if cached is not None and 0 <= (now - cached[0]).total_seconds() < QUOTE_FEED_PROBE_TTL_S:
            return cached[1]
        reason: str | None = None
        if self.prices is None:
            reason = "stock quote feed not configured"
        else:
            try:
                got = await self.prices.get_quotes((QUOTE_FEED_PROBE_SYMBOL,), purpose="order_sizing")
                quote = got.quotes.get(QUOTE_FEED_PROBE_SYMBOL)
                if quote is None:
                    reason = ("stock quote feed not live: "
                              + (got.missing.get(QUOTE_FEED_PROBE_SYMBOL) or "no quote"))
                elif not quote.is_market_hours:
                    reason = "stock quote feed not live: probe quote is outside regular hours"
            except Exception as e:  # noqa: BLE001 - any failure is "not proven", never "live"
                reason = f"stock quote feed not live: {type(e).__name__}"
        self._quote_feed_probe = (now, reason)
        if reason is None:
            self._quote_feed_notice = False
        elif not self._quote_feed_notice:
            self._quote_feed_notice = True
            await self._alert("critical", "Stock quote feed not live",
                              f"{reason}. New stock buys are paused until a fresh quote arrives. "
                              "This does not pause stock exits, stops or IBKR options.")
        return reason

    async def _notify_stock_data_gap(self) -> None:
        if self._stock_data_notice:
            return
        self._stock_data_notice = True
        await self._alert("warning", "Stock research data unavailable",
                          "New stock buys are paused until the equity universe data is available. "
                          "This does not pause stock exits, stops or IBKR options.")

    async def _universe_price_ok(self, symbols: tuple[str, ...]) -> set[str]:
        if not symbols:
            return set()
        price_ok = getattr(self.fundamentals, "_price_ok", None)
        if callable(price_ok):
            return await price_ok(symbols)
        if self.prices is None:
            return set(symbols)
        try:
            batch = await self.prices.get_quotes(list(symbols), purpose="brief")
        except Exception:
            return set()
        return {
            s
            for s, q in batch.quotes.items()
            if q is not None
            and math.isfinite(px := float(getattr(q, "price", 0.0) or 0.0))
            and px >= 5.0
        }

    def _baseline_universe_due(self, now: datetime) -> bool:
        return self._baseline_universe_at is None or now - self._baseline_universe_at >= timedelta(hours=12)

    async def _list_universe(self) -> tuple[str, ...]:
        now = getattr(self.research_sources, "_active_universe_now", None) or _now_utc()
        cap = max(1, int(self.config.UNIVERSE_SIZE))
        priority = self._resolve_symbols(self.config.PRIORITY_SYMBOLS)[:cap]
        seen = set(priority)

        if (
            hasattr(self.fundamentals, "list_universe_with_baseline")
            and "list_universe" not in getattr(self.fundamentals, "__dict__", {})
        ):
            raw_downstream, baseline_downstream = await self.fundamentals.list_universe_with_baseline()
        else:
            raw_downstream = await self.fundamentals.list_universe()
            baseline_downstream = raw_downstream
        # Direct options scan keeps exact 185f9c6 baseline composition AND 12h refresh cadence
        # (pre-TipRanks, pre-round-robin), unaffected by <12h TipRanks invalidations; when due,
        # an empty refresh clears _baseline_universe_symbols immediately (falling back to sorted
        # active_symbols) while retaining last-success timestamp semantics so the next call retries.
        if self._baseline_universe_due(now):
            baseline_candidates = tuple(dict.fromkeys(
                self._resolve_symbols((*self.config.PRIORITY_SYMBOLS, *baseline_downstream))
            ))[:self.config.UNIVERSE_SIZE]
            self._baseline_universe_symbols = baseline_candidates
            if baseline_candidates:
                self._baseline_universe_at = now
        focus_set = set(self._pollable_focus(now=now))
        downstream = tuple(
            sym for sym in self._resolve_symbols(raw_downstream)
            if sym not in seen
        )
        non_focus_downstream = [sym for sym in downstream if sym not in focus_set]
        tr_cap = (
            int(self.config.TIPRANKS_UNIVERSE_SLICE)
            if non_focus_downstream
            else int(self.config.TIPRANKS_UNIVERSE_LIMIT)
        )
        remaining_after_priority = max(0, cap - len(priority))
        tipranks_names: tuple[str, ...] = ()
        selected_tr_key: tuple[object, ...] | None = None
        if self.tipranks is not None:
            selected_tr_key = tuple(self.tipranks.universe_cache_key(now))
            if remaining_after_priority > 0 and tr_cap > 0:
                # Bounded prefilter (<= TIPRANKS_UNIVERSE_LIMIT), then the same live-quote $5 floor
                # that other discovered names pass; verify snapshot key across await so mid-build
                # file removal or replacement never commits superseded candidates.
                for _attempt in range(3):
                    key_before = tuple(self.tipranks.universe_cache_key(now))
                    prefilter = tuple(
                        self.tipranks.universe_candidates(
                            now,
                            assets=self.assets,
                            exclude=seen | focus_set,
                        )
                    )
                    passed = await self._universe_price_ok(prefilter)
                    key_after = tuple(self.tipranks.universe_cache_key(now))
                    if key_after == key_before:
                        tipranks_names = tuple(
                            s for s in prefilter if s in passed
                        )[:min(remaining_after_priority, tr_cap)]
                        selected_tr_key = key_after
                        break
                else:
                    tipranks_names = ()
                    selected_tr_key = ("__unstable__",)
                seen.update(tipranks_names)

        remaining_after_tr = max(0, cap - len(priority) - len(tipranks_names))
        screener_names = tuple(sym for sym in downstream if sym not in seen)[:remaining_after_tr]

        self._universe_symbols = (*priority, *tipranks_names, *screener_names)
        self._tipranks_universe_symbols = tipranks_names
        if hasattr(self.research_sources, "record_tipranks_members"):
            self.research_sources.record_tipranks_members(tipranks_names, cache_key=selected_tr_key)
        source_counts = {
            "priority": len(priority),
            "tipranks": len(tipranks_names),
            "screener": len(screener_names),
        }
        if hasattr(self.research_sources, "record_universe_sources"):
            self.research_sources.record_universe_sources(source_counts)
        logger.info("Universe funnel sources: %s (total=%d)", source_counts, len(self._universe_symbols))
        return self._universe_symbols

    async def _stop_bars(self, symbol: str):
        getter = getattr(self.prices, "get_daily_bars", None)
        if getter is None:
            return ()
        return (await getter([symbol], sessions=60)).get(symbol, ())

    async def _shadow_bars(self, symbol, start, end):
        return (await self.prices.get_daily_bars([symbol], start_date=start, end_date=end)).get(symbol, ())

    async def _options_snapshot(self):
        return await self.ledger.refresh("option entry recheck")

    async def _option_spot(self, symbol: str):
        quote = (await self.prices.get_quotes([symbol], purpose="order_sizing")).quotes.get(symbol)
        return quote if quote is not None and getattr(quote, "symbol", symbol) == symbol else None

    def _option_universe(self) -> tuple[str, ...]:
        current = self.ledger.last_snapshot()
        held = (position.symbol for position in current.holdings) if current else ()
        # Baseline (pre-TipRanks) composition only: TipRanks never adds, removes or displaces option names.
        candidates = self._baseline_universe_symbols or self.assets.active_symbols()[:self.config.UNIVERSE_SIZE]
        equities = self._resolve_symbols((*held, *self._pollable_focus(), *self.config.PRIORITY_SYMBOLS, *candidates))
        if self._native_option_data():
            # The options-only cash index must not pass through the equity asset resolver.
            return tuple(dict.fromkeys(("XSP", *equities)))
        return equities

    def _native_option_data(self) -> bool:
        return getattr(getattr(getattr(self, "broker", None), "capabilities", None), "native_vol_history", False) is True

    def _options_report_quote_grade(self) -> str:
        provider = getattr(self, "_desk_provider", None)
        if self._native_option_data():
            read_grade = getattr(provider, "option_quote_grade", None)
            grade = read_grade(now=_now_utc()) if read_grade is not None else None
            return grade if grade in {"realtime", "delayed", "indicative"} else "unavailable"
        return "realtime" if provider is not None and provider.alpaca_feed() == "opra" else "indicative"

    async def market_gate(self, purpose: str, *, rule: str | None = None) -> GateDecision:
        if purpose != "protection" and self._shutdown:
            return GateDecision(False, "shutdown in progress")
        session_broker = self._session_broker()
        generation = self._broker_read_generation() if session_broker else None
        if session_broker and purpose != "entry":
            self._broker_entry_generation.set(None)
        if self._session_broker() and (reason := self._broker_session_block(require_app_sync=purpose == "entry")):
            return GateDecision(False, reason)
        stock_open = self._session_broker() and purpose == "entry" and rule != "options_entry"
        if stock_open and not self._stock_research_data_ready():
            return GateDecision(False, "stock research data unavailable")
        if purpose == "entry" and (locks := self._entry_safety_locks()):
            return GateDecision(False, "; ".join(locks))
        decision = await self.calendar.market_gate(purpose, rule=rule)
        if self._session_broker() and (reason := self._broker_session_block(require_app_sync=purpose == "entry")):
            return GateDecision(False, reason)
        if stock_open and not self._stock_research_data_ready():
            return GateDecision(False, "stock research data unavailable")
        if stock_open and decision.allowed and (reason := await self._stock_quote_feed_block()):
            return GateDecision(False, reason)
        # A signal or pause can arrive while awaiting the fresh market clock.
        if purpose == "entry" and (locks := self._entry_safety_locks()):
            return GateDecision(False, "; ".join(locks))
        if purpose != "protection" and self._shutdown:
            return GateDecision(False, "shutdown in progress")
        if decision.allowed and session_broker and purpose == "entry":
            if generation != self._broker_read_generation():
                return GateDecision(False, "IBKR connection changed during the entry check")
            self._broker_entry_generation.set(generation)
        return decision

    def _desk_enabled(self) -> bool:
        return getattr(getattr(self, "config", None), "OPTIONS_DESK_ENABLED", False) is True

    def _desk_frozen(self) -> bool:
        return (self.config.DATA_DIR / FREEZE_NAME).exists()

    def _desk_options_paused(self) -> bool:
        paused = getattr(config_helpers, "is_options_paused", None)
        return paused(self.config) if paused is not None else False

    def _option_family_stage(self, family) -> str:
        stage = self.options_ledger.stage_of(family.value) if self.options_ledger is not None else "probation"
        override = getattr(config_helpers, "resolve_family_stage_override", None)
        return (override(family.value, stage, config=self.config) or stage) if override is not None else stage

    def _desk_entry_open(self, now: datetime) -> bool:
        return (not self._desk_frozen() and resolve_mode(self.config).may_open
                and not self._desk_options_paused() and self._options_window_open(now))

    async def _option_order_gate(self, purpose: str) -> GateDecision:
        if purpose == "exit" and self._desk_enabled():
            return await self.market_gate(purpose, rule="options_regular_exit")
        if purpose != "entry" or not self._desk_enabled():
            if purpose == "entry" and self._session_broker():
                return await self.market_gate(purpose, rule="options_entry")
            return await self.market_gate(purpose)
        if not self._desk_entry_open(_now_et()):
            return GateDecision(False, "options entry freeze, pause, mode, or outside_options_window")
        decision = (await self.market_gate(purpose, rule="options_entry") if self._session_broker()
                    else await self.market_gate(purpose))
        if decision.allowed and not self._desk_entry_open(_now_et()):
            return GateDecision(False, "options entry freeze, pause, mode, or outside_options_window")
        return decision

    async def _reconcile_scheduler(self, reason: str) -> bool:
        try:
            async with asyncio.timeout(30):
                await self.ledger.refresh(reason, rebuild=self._needs_rebuild or bool(self.ledger.trading_block()))
            self._needs_rebuild = False
            result = self.ledger.last_reconcile()
            self._reconciled = not self.ledger.trading_block() and bool(result is None or result.get("clean"))
            if self._engine_resumed and self._reconciled:
                self._normalised = self.engine.normalised
            self._last_reconcile_at = _now_utc()
            if not self._session_broker():
                self._provider_health(self._broker_health_name(), "broker", True, None)
        except Exception as exc:
            self._reconciled = False
            if self._session_broker() and self._broker_read_generation() is None:
                return False  # The session notice describes transient transport loss.
            self._provider_health(self._broker_health_name(), "broker", False, type(exc).__name__)
            await self._alert("critical", "Broker reconciliation unavailable",
                              f"{reason}: {type(exc).__name__}. New entries are blocked.",
                              key="reconcile-unavailable")
        return self._reconciled

    def _session_broker(self) -> bool:
        return getattr(getattr(getattr(self, "broker", None), "capabilities", None), "session_recovery", False) is True

    def _broker_health_name(self) -> str:
        return self.broker.capabilities.name if self._session_broker() else "alpaca"

    def _broker_read_generation(self) -> int | None:
        if getattr(self.broker, "ready", False) is not True:
            return None
        generation = getattr(self.broker, "connection_generation", None)
        return generation if type(generation) is int and generation >= 0 else None

    def _broker_session_block(self, *, require_app_sync: bool) -> str | None:
        generation = self._broker_read_generation()
        if generation is None:
            return "IBKR Gateway is disconnected or still synchronizing"
        if getattr(self.broker, "writable", False) is not True:
            return "IBKR is read-only"
        if generation != self._broker_epoch_generation:
            return "IBKR account has not been verified against this trading book"
        if require_app_sync and (self._reconciled_broker_generation != generation or not self._reconciled):
            return "IBKR is connected; fresh position and order reconciliation is pending"
        return None

    def _broker_write_admission(self) -> str | None:
        # Adapter calls this immediately before sending, even if an earlier gate
        # already ran before contract qualification or other awaited work.
        if reason := self._broker_session_block(require_app_sync=False):
            return reason
        generation = self._broker_read_generation()
        if (generation == self._broker_recovery_generation
                and asyncio.current_task() is self._broker_recovery_task):
            # Execution resume may cancel a recovered working order or protect
            # a proved fill. Its own broker reads are already generation-guarded.
            return None
        if generation != self._stock_broker_generation:
            return "IBKR account and orders have not reconciled since reconnect"
        admitted = self._broker_entry_generation.get()
        if admitted is not None and (
            generation != admitted or generation != self._reconciled_broker_generation or not self._reconciled
        ):
            return "IBKR entry conditions changed; a new order check is required"
        return None

    async def _broker_session_notices(self) -> None:
        generation = self._broker_read_generation()
        snapshots = self.ledger.last_snapshot()
        watch_only = getattr(snapshots, "watch_only_symbols", ())
        owned = any(meta.symbol not in watch_only and meta.opened_source != "import"
                    for meta in self.ledger.all_open_meta()) or bool(self.options is not None and self.options.live())
        if generation is None:
            state = "offline"
        elif getattr(self.broker, "writable", False) is not True:
            state = "read-only-exposed" if owned else "read-only"
        elif generation != self._broker_epoch_generation:
            state = "account-unverified"
        elif self._reconciled and generation == self._reconciled_broker_generation:
            state = "reconciled"
        else:
            state = "syncing"
        old = self._broker_session_notice
        if old == state or (old == "offline" and state == "syncing"):
            return
        self._broker_session_notice = state
        if state != "reconciled":
            # The plain alert below distinguishes read-only access from transport loss.
            failure = getattr(self.health, "record_failure", None)
            if failure is not None:
                failure(self._broker_health_name(), "broker", summary=f"IBKR {state}", required=True,
                        force_unhealthy=True)
        if state == "offline":
            await self._alert(
                "warning", "IBKR Gateway is unavailable",
                "New trades are paused. The bot cannot submit exits or change stops while disconnected. "
                "It will retry. If Gateway asks you to sign in, approve it in the private Gateway console.",
            )
        elif state == "read-only-exposed":
            await self._alert("critical", "IBKR is read-only with open bot positions",
                              "Automated exits and stop changes cannot submit. Check existing broker orders privately.")
        elif state == "read-only":
            logger.info("IBKR is read-only. Stock normalization and order monitoring will not submit orders.")
        elif state == "account-unverified":
            await self._alert(
                "critical" if owned else "warning", "IBKR account does not match this trading book",
                "No orders can be sent while the account for this trading book is unverified. "
                "Check the account and state directory privately.",
            )
        elif state == "reconciled" and old in {
            "offline", "syncing", "read-only", "read-only-exposed", "account-unverified",
        }:
            await self._alert("info", "IBKR Gateway recovered",
                              "The bot reconciled current positions and orders. Normal entry and risk rules still apply.")

    async def _sync_session_broker(self, reason: str):
        """Prove both books against one Gateway generation before admitting opens."""
        permission_probe = getattr(getattr(self.broker, "capabilities", None), "option_permission_probe", False)
        if permission_probe:
            self.broker.book_epoch_id = None
        generation = self._broker_read_generation()
        if generation is None:
            self._reconciled = False
            self._reconciled_broker_generation = None
            self._broker_epoch_generation = None
            self._stock_broker_generation = None
            await self._broker_session_notices()
            return None
        writable = getattr(self.broker, "writable", False) is True
        self._reconciled_broker_generation = None
        preflight = broker_epoch.broker_preflight(self.store, self.broker)
        if not preflight.ok or not preflight.bound:
            self._reconciled = False
            self._broker_epoch_generation = self._stock_broker_generation = None
            await self._broker_session_notices()
            return None
        if permission_probe:
            self.broker.book_epoch_id = broker_epoch.read(self.store).epoch_id
            self.broker.on_option_permission_dark = self._queue_option_permission_dark
        self._broker_epoch_generation = generation
        if writable and self.engine is not None and self._recovered_orders_generation != generation:
            if self._recovered_orders_generation is None:
                boot_options_ledger(self.options_ledger)
                self.ledger.mark_submitting_ambiguous()
            self._broker_recovery_task = asyncio.current_task()
            self._broker_recovery_generation = generation
            try:
                await self._resume_execution()
            except Exception:
                self._reconciled = False
                await self._broker_session_notices()
                return None
            finally:
                self._broker_recovery_task = None
                self._broker_recovery_generation = None
            self._recovered_orders_generation = generation
        if not await self._reconcile_scheduler(reason):
            self._stock_broker_generation = None
            await self._broker_session_notices()
            return None
        self._stock_broker_generation = generation if self._broker_read_generation() == generation else None
        option_report = None
        if self.options is not None:
            try:
                async with asyncio.timeout(MONITOR_TIMEOUT):
                    option_report = await self.options.reconcile(_now_utc())
            except Exception:
                self._reconciled = False
            else:
                self._reconciled = bool(option_report.clean and not option_report.deliveries)
        if self._broker_read_generation() != generation:
            self._reconciled = False
        self._reconciled_broker_generation = generation if self._reconciled else None
        if self._reconciled and writable:
            self._provider_health(self._broker_health_name(), "broker", True, None)
        await self._broker_session_notices()
        return option_report if self._reconciled else None

    def _queue_option_permission_dark(self, family: str, title: str, body: str) -> None:
        self._queue_ledger_alert("critical", title, body, key=f"ibkr_option_permission:{family}")

    def _publish_runtime(self):
        desk_fields = {}
        if self._desk_enabled():
            desk_fields = {
                "options_desk_enabled": True,
                "options_deploy_quiet": bool(
                    self._desk_frozen() and self._desk_freeze_read_at is not None
                    and timedelta() <= _now_utc() - self._desk_freeze_read_at < timedelta(seconds=60)
                    and "options" not in self._job_tasks
                    and (self._options_task is None or self._options_task.done())
                    and self._desk_options_quiet()
                ),
            }
        self.runtime.publish(self.calendar.state, ready=self._state_ready, reconciled=self._reconciled,
                             entries_enabled=self._entries_enabled(), **desk_fields)

    def _desk_options_quiet(self) -> bool:
        if self.options is None:
            return False
        blocked = {StructState.PENDING, StructState.CLOSING, StructState.UNKNOWN, StructState.REPAIR}
        return all(st.st not in blocked for st in self.options.live())

    def _queue_desk_stress(self) -> None:
        # Synchronous signal only: the equity fill/stop path never calls
        # the desk evaluator or waits for an options provider or lock.
        if not self._shutdown:
            self._desk_stress_requested = True

    def _drive_desk_stress(self, snapshot) -> None:
        if self._shutdown:
            return
        if snapshot is not None and self._reconciled:
            provider = getattr(self, "_desk_provider", None)
            observe = getattr(getattr(provider, "context", None), "observe_session_start", None)
            if observe is not None:
                try:
                    observe(_now_utc(), snapshot=snapshot)
                except (ArithmeticError, TypeError, ValueError, RuntimeError):
                    # A missing anchor blocks IBKR option entries, not protection.
                    logger.warning("options session-start equity anchor unavailable")
            quantities = tuple(sorted((holding.symbol, holding.qty) for holding in snapshot.holdings))
            if self._desk_stock_quantities is not None and quantities != self._desk_stock_quantities:
                self._queue_desk_stress()  # includes stops and broker-side fills not in ExecutionEngine
            self._desk_stock_quantities = quantities
        refresh = getattr(self.options, "refresh_desk_stress", None)
        if refresh is None or not self._desk_stress_requested or "options-stress" in self._job_tasks:
            return
        self._desk_stress_requested = False
        self._job_tasks["options-stress"] = asyncio.create_task(
            self._run_desk_stress(refresh), name="stock-agent:options-stress",
        )

    async def _run_desk_stress(self, refresh) -> None:
        async with asyncio.timeout(15):
            await refresh(reason="broker_stock_fill", now=_now_utc())

    async def _recover_missed_options_close(self, recover, snapshot) -> None:
        try:
            async with asyncio.timeout(5):
                await recover(_now_utc(), snapshot=snapshot)
        except Exception as exc:
            logger.warning("Options startup close recovery incomplete: %s", type(exc).__name__)

    async def startup(self) -> None:
        """Prepare the single-writer ledger and resume broker lifecycle before any orders."""
        if self._state_ready or self._shutdown:
            return
        mode = self.config.MODE.upper()
        logger.info("Stock Agent starting in %s mode", mode)
        expected = {
            "PAPER": "https://paper-api.alpaca.markets",
            "LIVE": "https://api.alpaca.markets",
        }.get(mode)
        if not self._session_broker() and (expected is None or self.config.ALPACA_BASE_URL.rstrip("/") != expected):
            raise ValueError("trading mode does not match broker host")
        boot = prepare_ledger(
            self.ledger, self.config.DATA_DIR, options_importer=import_legacy_options,
            broker_name=getattr(self.config, "BROKER", None) or self._broker_health_name(),
        )
        if boot.epoch_block:
            raise ValueError("Trading book mismatch; select the correct broker state directory or run the cut-over")
        self._needs_rebuild = boot.needs_rebuild
        if isinstance(self.health, ProviderHealthRegistry):
            self.health.load_state()
        if isinstance(self.assets, AssetRegistry):
            self.assets.load_state()
        if isinstance(self.news, NewsService):
            self.news.load_state()
        if isinstance(self.macro, MacroMonitor):
            self.macro.load_state()
        if isinstance(self.options, OptionsManager):
            if not self._session_broker():
                boot_options_ledger(self.options_ledger)  # first switch-on only; no-op with the flag off
            self.options.load_state()
        if isinstance(self.fmp_plan, FmpPlanDetector) and getattr(self.config, "FMP_API_KEY", ""):
            try:
                async with asyncio.timeout(6):
                    await self.fmp_plan.probe(now=_now_utc())
            except Exception as exc:
                logger.warning("FMP startup plan probe deferred: %s", type(exc).__name__)
        if not boot.health.ok:
            await self._alert("critical", "State needs broker rebuild",
                              "The previous state was quarantined; new entries stay blocked until recovery.")
        if not self._session_broker():
            self.ledger.mark_submitting_ambiguous()
        if self._session_broker():
            if set_write_admission := getattr(self.broker, "set_write_admission", None):
                set_write_admission(self._broker_write_admission)
            if set_entry_pause := getattr(self.broker, "set_entry_pause", None):
                set_entry_pause(self._entry_pause_now)
            if set_sink_witness := getattr(self.broker, "set_sink_witness", None):
                set_sink_witness(owner=self, config=self.config, paths=self._pause_witness_paths(),
                                 flags=self._pause_witness_flags())
            self._wire_broker_alerts()
            try:
                async with asyncio.timeout(8):
                    await self.broker.connect()
            except Exception:
                # The adapter supervisor owns retries even when the first attempt fails.
                logger.info("IBKR Gateway startup handshake is pending")
        await self.calendar.refresh()
        # Resolve aliases for yesterday's book before reconcile can archive an old ticker.
        if not self._shutdown and self.ledger.all_open_meta():
            try:
                async with asyncio.timeout(8):
                    await self._refresh_assets()
            except Exception as exc:
                await self._alert("warning", "Startup asset refresh pending", type(exc).__name__,
                                  key="assets-startup")
        if not self._session_broker() and not self._shutdown and self.engine is not None:
            try:
                # Bind lost HTTP replies to broker order IDs before a reconcile
                # can record one of our own fills as an unexplained import.
                await self._resume_execution()
            except TimeoutError:
                await self._alert("warning", "Order recovery is still pending",
                                  "The scheduler will keep retrying; new entries are blocked.",
                                  key="order-resume")
        if not self._session_broker() and not self._shutdown and self._engine_resumed:
            await self._reconcile_scheduler("startup")
        option_report = None
        if not self._shutdown and self._session_broker():
            option_report = await self._sync_session_broker("startup")
        elif not self._shutdown and self._last_reconcile_at is not None and isinstance(self.options, OptionsManager):
            try:
                async with asyncio.timeout(8):
                    option_report = await self.options.reconcile(_now_utc())
            except Exception as exc:
                await self._alert("warning", "Option startup reconcile pending", type(exc).__name__,
                                  key="options-startup")
        if self._shutdown:
            return
        self._review_options_stages(_now_utc())
        self._state_ready = True
        self._publish_runtime()
        startup_at = _now_et()
        self._schedule_job("assets_startup", startup_at.isoformat(), self._refresh_assets, timeout=30)
        provider = getattr(self, "_desk_provider", None)
        if provider is not None and resolve_mode(self.config).may_manage:
            self._job_tasks["options-provider-startup"] = asyncio.create_task(
                provider.probe(), name="stock-agent:options-provider-startup",
            )
            if self._reconciled and option_report is not None and option_report.clean and not option_report.deliveries:
                recover = getattr(getattr(provider, "context", None), "recover_missed_close", None)
                snapshot = self.ledger.last_snapshot()
                if recover is not None and snapshot is not None:
                    self._job_tasks["options-missed-close-startup"] = asyncio.create_task(
                        self._recover_missed_options_close(recover, snapshot),
                        name="stock-agent:options-missed-close-startup",
                    )
        notify_systemd("READY=1\nSTATUS=Scheduler running; entry gates checked separately")
        await self._alert("info", "Stock agent started",
                          f"{mode}; broker reconciled: {self._reconciled}; entries enabled: {self._entries_enabled()}")
        if not self._session_broker() or self._broker_session_block(require_app_sync=False) is None:
            await self._alert_entry_locks()

    async def run(self):
        """Validate and recover before scheduling money work; exit promptly on SIGTERM."""
        # risk on B8 / lead ruling (B9): the incident page drain is its own loop-owned task
        start = getattr(self.alerts, "start_incident_delivery", None) if isinstance(self.alerts, AlertService) else None
        if start is not None:
            try:
                start()
            except Exception as exc:  # noqa: BLE001 - visible; ordinary alerts unaffected
                logger.error("Incident page delivery did not start: %s", type(exc).__name__)
        try:
            await self.startup()
            while not self._shutdown:
                try:
                    await self._tick_until_stopped()
                    if self._shutdown:
                        break
                    self._publish_runtime()
                    notify_systemd("WATCHDOG=1")
                    self._schedule_notifications()
                except Exception as exc:
                    logger.error("Scheduler cycle failed: %s", type(exc).__name__)
                    await self._report_exception("scheduler tick", exc)
                if not self._shutdown:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=TICK_SECONDS)
                    except TimeoutError:
                        pass
        except Exception as exc:
            await self._report_exception("scheduler startup", exc, critical=True)
            raise
        finally:
            await self._cleanup()

    async def _cleanup_incident_delivery(self) -> None:
        """Risk on B8 / lead ruling (B9): the incident drain stops (its in-flight item finalised
        and persisted) before the sinks it uses are closed; a parent cancellation propagates."""
        stop = getattr(self.alerts, "stop_incident_delivery", None) if isinstance(self.alerts, AlertService) else None
        if stop is None:
            return
        try:
            async with asyncio.timeout(2):
                await stop()
        except Exception as exc:  # noqa: BLE001 - the seal ran in stop's finally; reported there
            logger.error("Incident page delivery did not stop cleanly (%s); see the seal report",
                         type(exc).__name__)

    def _schedule_notifications(self) -> None:
        # lead N5 (B10): idempotent (a no-op while the drain task runs; restarts a dead one)
        start = getattr(self.alerts, "start_incident_delivery", None) if isinstance(self.alerts, AlertService) else None
        if start is not None:
            try:
                start()
            except Exception as exc:  # noqa: BLE001 - visible; ordinary alerts unaffected
                logger.error("Incident page delivery did not start: %s", type(exc).__name__)
        if self._telemetry_task is not None:
            if not self._telemetry_task.done():
                return
            if not self._telemetry_task.cancelled() and self._telemetry_task.exception() is not None:
                logger.warning("Notification lane exited unexpectedly")
        self._telemetry_task = asyncio.create_task(self._notification_tick(), name="stock-agent:notifications")

    async def _notification_tick(self) -> None:
        if isinstance(self.runtime, RuntimeStatus) and isinstance(self.alerts, AlertService):
            event = self.runtime.deployment_event()
            if event and event["at"] != self.store.kv_get("deploy.last_notified"):
                if self.alerts.alert_deploy_event(
                    event["event"], self.runtime.sha, reason=str(event.get("reason") or ""),
                    rollback=event["event"] == "rollback",
                ):
                    self.store.kv_set("deploy.last_notified", event["at"])
        self._review_options_stages(_now_utc())
        try:
            async with asyncio.timeout(6):
                note = "broker sync healthy" if self._reconciled else "broker sync needs attention"
                await self.heartbeat.tick(self.alerts, note=note)
        except Exception as exc:
            logger.warning("Heartbeat did not complete: %s", type(exc).__name__)
        try:
            async with asyncio.timeout(8):
                await self.alerts.flush(max_budget_sec=7)
        except Exception as exc:
            logger.warning("Alert delivery deferred: %s", type(exc).__name__)
        if ((provider := getattr(self, "_desk_provider", None)) is not None
                and not self._native_option_data() and resolve_mode(self.config).may_manage):
            try:
                await provider.refresh_alpaca_feed()
            except Exception as exc:
                logger.warning("Options quote feed refresh incomplete: %s", type(exc).__name__)
        if isinstance(self.fmp_plan, FmpPlanDetector) and getattr(self.config, "FMP_API_KEY", ""):
            try:
                async with asyncio.timeout(6):
                    await self.fmp_plan.maybe_reprobe(_now_utc())
            except Exception as exc:
                logger.debug("FMP daily plan reprobe deferred: %s", type(exc).__name__)

    async def _tick_until_stopped(self) -> None:
        tick = asyncio.create_task(self._tick(_now_et()))
        stopping = asyncio.create_task(self._stop_event.wait())
        try:
            done, _ = await asyncio.wait({tick, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if tick in done:
                tick.result()
        finally:
            # This coordinator only refreshes reads and launches owned, detached work.
            # The execution lanes are not cancelled here.
            for pending in (tick, stopping):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(tick, stopping, return_exceptions=True)

    async def _tick(self, now_et: datetime):
        """Run protection and maintenance first; research never holds this critical path."""
        if self._shutdown:
            return
        await self.calendar.refresh()
        if self._shutdown:
            return
        session_broker = self._session_broker()
        due = self._last_reconcile_at is None or _now_utc() - self._last_reconcile_at >= timedelta(seconds=90)
        if session_broker:
            generation = self._broker_read_generation()
            recover = getattr(self.broker, "writable", False) and generation != self._recovered_orders_generation
            if generation is None or generation != self._reconciled_broker_generation or not self._reconciled or due or recover:
                await self._sync_session_broker("scheduler tick")
            else:
                await self._broker_session_notices()
        elif not self._engine_resumed and self._last_reconcile_at is None:
            try:
                await self._resume_execution()
            except TimeoutError:
                return
        if not session_broker and (not self._reconciled or due):
            await self._reconcile_scheduler("scheduler tick")
        await self._collect_finished_jobs()
        if self._shutdown:
            return
        now_et = _now_et()
        day_key = now_et.date().isoformat()
        if self._desk_enabled() and self._desk_frozen() and not self._is_market_open(now_et):
            if (self._desk_freeze_read_at is None
                    or _now_utc() - self._desk_freeze_read_at >= timedelta(seconds=30)):
                if "options-freeze" not in self._job_tasks:
                    self._job_tasks["options-freeze"] = asyncio.create_task(self._reconcile_options_freeze())
        elif self._desk_enabled():
            self._desk_freeze_read_at = None
        snapshot = self.ledger.last_snapshot()
        if self._desk_enabled():
            self._drive_desk_stress(snapshot)
        if self._is_market_open(now_et):
            if not session_broker or self._broker_session_block(require_app_sync=False) is None:
                await self._evaluate_margin_guard(snapshot, now_et)
        else:
            # Check the first fresh post-close broker read, without waiting for
            # report cut-off. The later close job rechecks from its own book.
            market = self.calendar.state
            session = self.calendar.session_on(now_et.date())
            if (market.source is MarketSource.LIVE and market.status is MarketStatus.CLOSED
                    and session is not None and session.closes_at <= now_et < session.closes_at + timedelta(minutes=5)
                    and snapshot is not None and snapshot.as_of >= session.closes_at
                    and (not session_broker or self._broker_session_block(require_app_sync=False) is None)):
                await self._evaluate_margin_guard(snapshot, now_et, at_close=True)
        await self._monitor_probe_stops()
        await self._drive_order_lane(now_et)
        try:
            self._schedule_entry_handoff(now_et)
            self._schedule_research_catchup(now_et)
        except (ValueError, StateUnavailable, sqlite3.Error) as exc:
            await self._report_exception("Research catch-up", exc)
        if self._news_deferral is not None and self._news_deferral.day_key != day_key:
            self._news_deferral = None
        if self._is_market_open(now_et):
            if self._shutdown:
                return
            self._schedule_market_move_sample(now_et)
            if self.research is not None:
                slot = str(int(now_et.timestamp()) // NEWS_SECONDS)
                window_key = f"{day_key}:{slot}"
                if self._should_check_regime():
                    self._last_regime_at = now_et
                    if "catchup" not in self._job_tasks:
                        self._schedule_job("market_regime", window_key, self._check_for_market_event, timeout=90)
                if self._should_check_events():
                    await self._drive_live_news(now_et, day_key, window_key)
            if self._desk_enabled():
                self._drive_desk_provider_poll(now_et)
                self._drive_desk_scans(now_et)
            else:
                if self._should_run_options_scan(now_et):
                    self._schedule_job("options", day_key, self._run_options_job, timeout=180)
                self._drive_options_rescans(now_et)
            if self.options is not None:
                await self._drive_options_monitor(now_et)

        # Re-read the clock after the protection lane and schedule by actual session.
        now_et = _now_et()
        day_key = now_et.date().isoformat()
        if self._state_ready:
            self._flush_blocked_buy_overflow(now_et)
        if self._state_ready and (self._is_market_open(now_et) or self._in_preopen(
            now_et, start_minutes=180, end_minutes=0,
        )):
            await self._alert_entry_locks()
        jobs = (
            ("assets", self._should_refresh_assets, self._refresh_session_assets, 90),
            ("macro", self._should_run_macro_check, self._run_macro_check, 120),
            ("earnings", self._should_run_earnings_check, self._run_earnings_reactive, 900),
            ("prescan", self._should_run_daily_prescan, self._run_daily_prescan, None),
            ("morning_brief", self._should_send_morning_brief, self._send_morning_brief, 90),
            ("drawdown_close", self._should_send_daily_summary, self._close_drawdown, 55),
            ("daily_summary", self._summary_ready, self._send_daily_summary, 120),
            ("shadow_close", self._should_run_shadow_close, self._run_shadow_close, 240),
            ("research_shadow", self._should_run_research_shadow, self._run_research_shadow, 1500),
            ("weekly", self._should_run_weekly, self._run_weekly_analysis, 1500),
            ("midweek", self._should_run_midweek, self._run_midweek_analysis, 1500),
        )
        for name, due, callback, timeout in jobs:
            if name in {"earnings", "prescan", "weekly", "midweek"} and self.research is None:
                continue
            if name in {"weekly", "prescan", "midweek"} and "catchup" in self._job_tasks:
                continue
            if name in {"weekly", "midweek"} and "prescan" in self._job_tasks:
                continue
            if name == "prescan" and any(other in self._job_tasks for other in ("earnings", "weekly", "midweek")):
                continue
            if not self._shutdown and due(now_et):
                if name == "prescan":
                    launch, timeout = self._prescan_launch()
                    if launch is None or launch.session.date.isoformat() != day_key:
                        continue
                    callback = partial(callback, launch)
                key = self._research_week_key(now_et, name) if name in {"weekly", "midweek"} else day_key
                self._schedule_job(name, key, callback, timeout=timeout, replay=name not in {
                    "morning_brief", "daily_summary",
                })
        # lead PDT P1 hook, after this tick's close reporting was scheduled (H3); never
        # awaited here, never raises
        self._drive_pdt_coverage()

    async def _run_news_slot(self):
        return await self._run_held_news_check()

    async def _close_drawdown(self):
        now = _now_et()
        market = await self.calendar.refresh()
        session = self.calendar.session_on(now.date())
        if (market.source is not MarketSource.LIVE or market.status is not MarketStatus.CLOSED
                or session is None or now < session.closes_at):
            return JobOutcome(JobStatus.FAILED, detail={"reason": close_trust.CLOSE_CLOCK_UNVERIFIED})
        snapshot = await self.ledger.refresh("drawdown close")
        if snapshot.equity <= 0:
            return JobOutcome(JobStatus.FAILED, detail={"reason": close_trust.CLOSE_SNAPSHOT_NONPOSITIVE})
        if snapshot.as_of < session.closes_at:
            return JobOutcome(JobStatus.FAILED, detail={"reason": close_trust.CLOSE_SNAPSHOT_PRECLOSE})
        if abs(_now_utc() - snapshot.as_of) > timedelta(seconds=60):
            return JobOutcome(JobStatus.FAILED, detail={"reason": close_trust.CLOSE_SNAPSHOT_STALE})
        await self._evaluate_margin_guard(snapshot, now, at_close=True)
        if self.ledger.trading_block():
            return JobOutcome(JobStatus.FAILED, detail={"reason": close_trust.CLOSE_TRADING_BLOCK})
        marks = self.ledger.equity_marks("close", since=session.date)
        mark = next((item for item in marks if item.session_date == session.date), None)
        # On replay, report the persisted conservative fields of the recorded mark, never a refreshed value.
        trust_detail: dict = close_trust.persisted_detail(mark.extra) if mark is not None else {}
        if mark is None:
            # Close path only: a copy at conservative equity; raw snapshot quality is unchanged elsewhere.
            trust = close_trust.assess_close(snapshot, await self._underlying_session_closes(snapshot, session.date))
            if not trust.trusted:
                return JobOutcome(JobStatus.FAILED, detail=trust.detail())
            # A fully live close keeps today's outcome and mark; only a conservative close carries detail.
            trust_detail = trust.detail() if trust.conservative else {}
        previous = self.calendar.previous_session(session.date)
        if previous is None:
            return JobOutcome(JobStatus.FAILED, detail={"reason": "previous_session_unverified"})
        if mark is None:
            self._last_close_report = await close_session(
                self.ledger, trust.close_snapshot(snapshot), session.date, mark_extra=trust_detail or None)
            mark = next((item for item in self.ledger.equity_marks("close", since=session.date)
                         if item.session_date == session.date), None)
            if mark is None:
                return JobOutcome(JobStatus.FAILED, detail={**trust_detail, "reason": "close_mark_not_recorded"})
        if (provider := getattr(self, "_desk_provider", None)) is not None:
            try:
                async with asyncio.timeout(1):
                    if not await provider.context.close_session_guarded(now, snapshot=snapshot):
                        logger.warning("Options desk close mark unverified")
            except Exception as exc:
                logger.warning("Options desk close mark incomplete: %s", type(exc).__name__)
        try:
            state = self._drawdown_state()
        except ValueError:
            await self._alert("critical", "Invalid persisted drawdown",
                              "Existing high-water record retained; entries stay blocked.",
                              key="invalid-drawdown")
            return JobOutcome(JobStatus.FAILED, detail={"reason": "drawdown_record_invalid"})
        try:
            day = session.date.isoformat()
            net_flow = Decimal(0)
            if state.last_session is not None and state.last_session < day:
                last_day = date.fromisoformat(state.last_session)
                net_flow = sum(
                    (flow.amount for flow in self.ledger.cash_flows()
                     if flow.kind in DEPOSIT_KINDS and last_day < flow.date <= session.date),
                    Decimal(0),
                )
            updated = update_drawdown(
                state, day, mark.equity,
                previous_session=previous.date.isoformat(), net_external_flow=net_flow, config=self.config,
            )
        except (ValueError, InvalidOperation):
            await self._alert("critical", "Drawdown close could not be verified",
                              "External cash flows could not be reconciled to the close. "
                              "The existing high-water record was retained.",
                              key=f"invalid-drawdown-close:{session.date}")
            return JobOutcome(JobStatus.FAILED, detail={"reason": "drawdown_close_invalid"})
        # Commit the drawdown record before the ancillary close-limit check, so a failure there
        # cannot keep the brakes stale (drawdown state does not affect trims or portfolio checks).
        if updated != state:
            self.ledger.risk_state_set(DRAWDOWN_STATE_KEY, updated.to_record())
            before = (state.should_alert(self.config), state.is_throttled(self.config), state.paused)
            alert, throttled = updated.should_alert(self.config), updated.is_throttled(self.config)
            new_episode = updated.paused and updated.pause_start_session != state.pause_start_session
            if before != (alert, throttled, updated.paused) or new_episode:
                message = (
                    f"Rolling decision drawdown: {updated.decision_drawdown:.1%}; "
                    f"all-time drawdown: {updated.drawdown:.1%}. "
                )
                if new_episode:
                    message += "A new drawdown pause started. "
                elif state.paused and not updated.paused:
                    expired = updated.pause_sessions_governed >= self.config.DRAWDOWN_PAUSE_MAX_SESSIONS
                    why = "its session cap was reached" if expired else "the trusted-close recovery streak was met"
                    message += f"The drawdown pause lifted because {why}; other entry checks still apply. "
                if updated.paused:
                    message += f"The pause can lift when {self._drawdown_release_condition(updated)}. "
                if throttled:
                    message += "Throttled: half-size stock entries when allowed, no new borrowing or options."
                else:
                    message += "Drawdown throttle inactive."
                await self._alert(
                    "critical" if updated.paused else "warning" if alert or throttled else "info",
                    "Drawdown controls changed",
                    message,
                    key=f"drawdown:{session.date}",
                )
        risk_result = await self._evaluate_close_limits(snapshot, session.date, previous.date)
        if trust_detail:
            if risk_result is None:
                risk_result = JobOutcome(JobStatus.DONE, detail=dict(trust_detail))
            else:
                risk_result = JobOutcome(risk_result.status, risk_result.intents,
                                         {**trust_detail, **dict(risk_result.detail or {})},
                                         risk_result.option_candidates)
        return risk_result

    async def _underlying_session_closes(self, snapshot, session_date: date) -> dict[str, Decimal]:
        """Official session closes for unpriced short legs' underlyings that are not held."""
        needed = close_trust.short_leg_underlyings(snapshot)
        getter = getattr(self.prices, "get_daily_bars", None)
        if not needed or getter is None:
            return {}
        try:
            bars = await getter(list(needed), start_date=session_date, end_date=session_date)
        except Exception:
            logger.warning("Session closes for option underlyings unavailable", exc_info=True)
            return {}
        return {symbol: bar.close for symbol, rows in bars.items() for bar in rows
                if bar.session_date == session_date}

    async def _evaluate_close_limits(self, snapshot, session_date: date, previous_session: date):
        controls = self._risk_controls()
        breaches = self.risk.evaluate_portfolio(snapshot, controls=controls, include_pending=False)
        if any(breach.kind == "invalid_risk_input" for breach in breaches):
            return JobOutcome(JobStatus.FAILED, detail={"reason": "close_risk_input_unverified"})
        key = "a6.close_drift"
        state = self.ledger.risk_state_get(key, {})
        counts = {(kind, scope): n for kind, scope, n in state.get("counts", ())}
        day = session_date.isoformat()
        if state.get("session") != day:
            previous = counts if state.get("session") == previous_session.isoformat() else {}
            counts = self.risk.advance_drift_counters(breaches, previous)
            self.ledger.risk_state_set(key, {"session": day, "counts": [
                [kind, scope, n] for (kind, scope), n in sorted(counts.items())
            ]})
        if breaches:
            await self._alert("warning", "Portfolio at or beyond risk limits", "\n".join(
                f"{b.kind} {b.key}: {b.value} (limit {b.cap})" for b in breaches
            ), key=f"risk-limit-close:{day}")
        plans = self.risk.plan_remediation(snapshot, consecutive_closes=counts, controls=controls)
        if any(plan.kind is TradeKind.SELL for plan in plans):
            following = self.calendar.next_session(session_date)
            if following is None:
                return JobOutcome(JobStatus.FAILED, detail={"reason": "trim_session_unverified"})
            intents = self._trim_intents(
                snapshot, plans, "limit_drift", day, following,
                consecutive_closes=[[kind, scope, n] for (kind, scope), n in sorted(counts.items())],
            )
            return JobOutcome(JobStatus.DONE, intents=intents)
        return None

    def _trim_intents(
        self, snapshot, plans, source: str, event: str, session, *, eligible_at=None, **proof,
    ) -> tuple[NewIntent, ...]:
        intents = []
        for plan in plans:
            if plan.kind is not TradeKind.SELL or not (holding := snapshot.holding(plan.symbol)):
                continue
            intents.append(NewIntent(
                symbol=plan.symbol, side="sell", kind="trim", origin=source,
                dedupe_key=f"{'a13' if source == 'margin_buffer' else 'a6'}:{source}:{event}:{plan.symbol}",
                position_id=holding.meta.position_id if holding.meta else None,
                reference_price=plan.price,
                session_date=session.date, next_attempt_at=eligible_at or session.opens_at + timedelta(minutes=5),
                expires_at=session.closes_at,
                meta={"rule": {"option_delivery": "assignment", "margin_buffer": "margin_buffer"}.get(
                    source, "risk_limit"),
                      "qty": str(plan.qty), "reason": plan.reason, **proof},
            ))
        return tuple(intents)

    async def _queue_delivery_trims(self, now: datetime) -> None:
        session = self.calendar.session_on(now.date())
        if (session is None or now < session.opens_at + timedelta(minutes=5)
                or now >= session.closes_at or not (await self.market_gate("exit", rule="assignment")).allowed):
            return
        previous = self.calendar.previous_session(session.date)
        if previous is None:
            return
        deliveries = self.store.query(
            "SELECT activity_id, symbol, ts FROM broker_activities WHERE activity_type='OPTRD'"
            " AND qty>0 AND LOWER(COALESCE(side,'')) NOT LIKE 'sell%'"
            " AND ts>=? ORDER BY ts, activity_id", (previous.date.isoformat(),),
        )
        if not deliveries:
            return
        key = "a6.delivery_processed"
        processed = self.ledger.risk_state_get(key, {})
        retained = {row["activity_id"]: processed[row["activity_id"]] for row in deliveries
                    if row["activity_id"] in processed}
        pending = [row for row in deliveries if row["activity_id"] not in retained]
        if not pending:
            return
        snapshot = await self.ledger.refresh("option delivery risk check")
        if snapshot.quality != "live" or self.ledger.trading_block() or snapshot.equity <= 0:
            return
        controls = self._risk_controls()
        if any(b.kind == "invalid_risk_input" for b in self.risk.evaluate_portfolio(
            snapshot, controls=controls, include_pending=False,
        )):
            return
        for row in pending:
            activity, symbol, ts = row["activity_id"], row["symbol"], row["ts"]
            try:
                delivered_at = datetime.fromisoformat(ts) if "T" in ts else None
                delivered_day = (delivered_at.astimezone(ET).date() if delivered_at and delivered_at.tzinfo
                                 else date.fromisoformat(ts[:10]))
            except ValueError:
                continue
            if delivered_day > session.date or (delivered_at and delivered_at.tzinfo
                                                  and delivered_at >= session.opens_at):
                continue
            if symbol and (holding := snapshot.holding(symbol)) and holding.qty > 0:
                plans = self.risk.plan_remediation(snapshot, broker_action=True, broker_symbol=symbol,
                                                   controls=controls)
                intents = self._trim_intents(snapshot, plans, "option_delivery", session.date.isoformat(), session,
                                            delivery_symbol=symbol)
                if intents:
                    self.ledger.enqueue_intents(intents)
                    await self._alert("warning", f"Option delivery triggered a trim for {symbol}",
                                      "Queued for execution against the reconciled book.",
                                      key=f"option-delivery:{activity}")
            retained[activity] = ts
        if retained != processed:
            self.ledger.risk_state_set(key, retained)

    def _summary_ready(self, now: datetime) -> bool:
        if not self._should_send_daily_summary(now):
            return False
        close = self.ledger.job_status("drawdown_close", now.date().isoformat())
        return bool(close and (close.status is JobStatus.DONE or (
            close.status is JobStatus.FAILED and close.attempts >= MAX_JOB_ATTEMPTS
        )))

    def _should_run_shadow_close(self, now: datetime) -> bool:
        session = self.calendar.session_on(now.date())
        return bool(session and now >= session.closes_at + timedelta(minutes=16))

    def _weekly_shadow_due(self, now: datetime) -> bool:
        following = self.calendar.next_session(now.date())
        return bool(following and (following.date - timedelta(days=following.date.weekday())).isoformat()
                    != week_key(now))

    def _should_run_research_shadow(self, now: datetime) -> bool:
        return (
            self.research is not None and
            (getattr(self.config, "RESEARCH_SHADOW_BUY_SECOND_OPINION", False)
             or (getattr(self.config, "RESEARCH_SHADOW_WEEKLY_DEEP", False) and self._weekly_shadow_due(now)))
            and self._should_run_shadow_close(now)
        )

    async def _run_research_shadow(self):
        now = _now_et()
        if not self._should_run_research_shadow(now):
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "shadow_window_closed"})
        detail = await run_shadow_research(
            self.analyst, self.research_store, now,
            buys=self.config.RESEARCH_SHADOW_BUY_SECOND_OPINION,
            weekly=self.config.RESEARCH_SHADOW_WEEKLY_DEEP and self._weekly_shadow_due(now),
        )
        return JobOutcome(JobStatus.DONE, detail=detail)

    def _should_refresh_assets(self, now: datetime) -> bool:
        session = self.calendar.session_on(now.date())
        return bool(session and session.opens_at - timedelta(hours=6) <= now < session.closes_at)

    async def _refresh_session_assets(self):
        return await self._refresh_assets(force=True)

    async def _run_shadow_close(self):
        day = _now_et().date()
        snapshot = self.ledger.last_snapshot()
        if snapshot is None or not any(m.session_date == day for m in self.ledger.equity_marks("close", since=day)):
            return JobOutcome(JobStatus.FAILED, detail={"reason": "trusted_close_pending"})
        report = await close_session(self.ledger, snapshot, day, daily_bars=self._shadow_bars)
        self._last_close_report = report
        missing = sum(w.startswith("shadow stop") for w in report.warnings)
        return JobOutcome(JobStatus.FAILED if missing else JobStatus.DONE,
                          detail={"shadow_rows": report.shadow_rows, "warnings": missing})

    def _has_matching_deferral_journal_leg(
        self,
        leg: str,
        ep_window: str,
        persisted_s: float,
        *,
        warn_on_error: bool = True,
    ) -> bool:
        matcher = (
            _matches_deferral_decision_record
            if leg == "decision"
            else _matches_deferral_bound_record
        )
        try:
            for rec in self.journal.read(kinds={leg}):
                if matcher(rec, ep_window, persisted_s):
                    return True
        except Exception as exc:
            if warn_on_error:
                logger.warning(
                    "live_news deferral journal read failed: window=%s leg=%s err=%s",
                    ep_window,
                    leg,
                    type(exc).__name__,
                )
        return False

    def _confirm_deferral_journal_leg(self, ep: _NewsDeferral, leg: str) -> bool:
        is_decision = leg == "decision"
        state = ep.decision_state if is_decision else ep.deferral_state
        if state is _DeferralLegState.CONFIRMED:
            return True
        ep_window = ep.first_window
        persisted_s = ep.persisted_deferred_s
        if persisted_s is None:
            return False
        if self._has_matching_deferral_journal_leg(
            leg,
            ep_window,
            persisted_s,
            warn_on_error=state is not _DeferralLegState.UNKNOWN,
        ):
            if is_decision:
                ep.decision_state = _DeferralLegState.CONFIRMED
            else:
                ep.deferral_state = _DeferralLegState.CONFIRMED
            return True
        if state is _DeferralLegState.UNKNOWN:
            return False
        if is_decision:
            outcome = self.journal.append_outcome(
                "decision",
                event="job_finished",
                job="live_news_deferral",
                window_key=ep_window,
                status=JobStatus.FAILED.value,
                intent_ids=[],
                detail={"reason": "deferral_bound_exceeded", "deferred_s": persisted_s},
            )
        else:
            outcome = self.journal.append_outcome(
                "research.news_deferral",
                status="bound_exceeded",
                reason="deferral_bound_exceeded",
                window_key=ep_window,
                deferred_s=persisted_s,
            )
        status = outcome.status
        seq = outcome.seq
        if status is JournalAppendStatus.ACK:
            if is_decision:
                ep.decision_state = _DeferralLegState.CONFIRMED
                ep.decision_seq = seq
            else:
                ep.deferral_state = _DeferralLegState.CONFIRMED
                ep.deferral_seq = seq
            return True
        if status is JournalAppendStatus.NO_BYTES:
            if is_decision:
                ep.decision_state = _DeferralLegState.NO_BYTES
            else:
                ep.deferral_state = _DeferralLegState.NO_BYTES
            logger.warning(
                "live_news deferral journal leg retry pending: window=%s leg=%s outcome=%s",
                ep_window,
                leg,
                status.value,
            )
            return False
        if is_decision:
            ep.decision_state = _DeferralLegState.UNKNOWN
            if not ep.decision_warned:
                ep.decision_warned = True
                logger.warning(
                    "live_news blocked: deferral journal leg unconfirmed: window=%s leg=%s",
                    ep_window,
                    leg,
                )
        else:
            ep.deferral_state = _DeferralLegState.UNKNOWN
            if not ep.deferral_warned:
                ep.deferral_warned = True
                logger.warning(
                    "live_news blocked: deferral journal leg unconfirmed: window=%s leg=%s",
                    ep_window,
                    leg,
                )
        return False

    async def _admit_news_deferral_bound_alert(self, ep: _NewsDeferral) -> bool:
        if ep.bound_published:
            return True
        ep_window = ep.first_window
        persisted_s = ep.persisted_deferred_s
        if persisted_s is None:
            return False
        exact_key = f"news-deferral-bound:{ep_window}"
        title = "live_news deferral bound exceeded"
        body = f"reason=deferral_bound_exceeded deferred_s={persisted_s}"
        svc = self.alerts
        if svc is None:
            logger.warning(
                "live_news deferral leg unconfirmed: window=%s leg=%s",
                ep_window,
                "alert",
            )
            return False
        if isinstance(svc, AlertService):
            if any(item.event.key == exact_key for item in svc.outbox):
                ep.bound_published = True
                return True
            had_active_before = exact_key in svc.active_keys
            try:
                res = svc.alert("warning", title, body, key=exact_key)
            except Exception as exc:
                if any(item.event.key == exact_key for item in svc.outbox):
                    logger.warning(
                        "live_news deferral leg post-enqueue error: window=%s leg=%s err=%s",
                        ep_window,
                        "alert",
                        type(exc).__name__,
                    )
                    ep.bound_published = True
                    return True
                if not had_active_before and exact_key in svc.active_keys:
                    svc.active_keys.pop(exact_key, None)
                logger.warning(
                    "live_news deferral leg unconfirmed: window=%s leg=%s err=%s",
                    ep_window,
                    "alert",
                    type(exc).__name__,
                )
                return False
            if res is True or any(item.event.key == exact_key for item in svc.outbox):
                ep.bound_published = True
                return True
            logger.warning(
                "live_news deferral leg unconfirmed: window=%s leg=%s",
                ep_window,
                "alert",
            )
            return False
        try:
            alert_fn = getattr(svc, "alert", None)
            if not callable(alert_fn):
                logger.warning(
                    "live_news deferral leg unconfirmed: window=%s leg=%s",
                    ep_window,
                    "alert",
                )
                return False
            result = alert_fn("warning", title, body, key=exact_key)
            if inspect.isawaitable(result):
                async with asyncio.timeout(2):
                    result = await result
                if self._shutdown:
                    if result is True:
                        ep.bound_published = True
                    raise asyncio.CancelledError() from None
        except Exception as exc:
            logger.warning(
                "live_news deferral leg unconfirmed: window=%s leg=%s err=%s",
                ep_window,
                "alert",
                type(exc).__name__,
            )
            return False
        if result is True:
            ep.bound_published = True
            return True
        logger.warning(
            "live_news deferral leg unconfirmed: window=%s leg=%s",
            ep_window,
            "alert",
        )
        return False

    async def _maybe_record_news_deferral_bound(self, deferred_s: float) -> bool:
        ep = self._news_deferral
        if ep is None:
            return True
        if (
            ep.bound_latched
            and ep.decision_state is _DeferralLegState.CONFIRMED
            and ep.deferral_state is _DeferralLegState.CONFIRMED
            and ep.bound_published
        ):
            return True
        if ep.persisted_deferred_s is None and deferred_s < NEWS_MAX_DEFERRAL_SECONDS:
            return True
        ep_window = ep.first_window
        if ep.persisted_deferred_s is None:
            try:
                committed, _newly_transitioned, persisted_s = _record_news_deferral_bound_verified(
                    self.ledger.store,
                    ep_window,
                    now=self.ledger.now(),
                    deferred_s=deferred_s,
                )
                if not committed:
                    raise StateUnavailable("deferral bound persistence unconfirmed")
            except (ValueError, OSError, StateUnavailable, sqlite3.Error) as exc:
                if isinstance(exc, OSError) and not isinstance(exc, StateUnavailable):
                    exc = StateUnavailable("state database file unavailable")
                logger.warning(
                    "live_news_deferral persistence failed: window=%s err=%s",
                    ep_window,
                    type(exc).__name__,
                )
                await self._report_exception("live_news_deferral", exc)
                return False
            ep.persisted_deferred_s = float(persisted_s)
        if not self._confirm_deferral_journal_leg(ep, "decision"):
            return False
        if not self._confirm_deferral_journal_leg(ep, "research.news_deferral"):
            return False
        if not await self._admit_news_deferral_bound_alert(ep):
            return False
        ep.bound_latched = True
        return True

    async def _drive_live_news(self, now_et: datetime, day_key: str, window_key: str) -> None:
        mono_now = asyncio.get_running_loop().time()
        if self.research.analysis_busy() or bool(ANALYSIS_LOCK_JOBS & self._job_tasks.keys()):
            if self._news_deferral is None:
                self._news_deferral = _NewsDeferral(
                    day_key=day_key,
                    first_window=window_key,
                    started_mono=mono_now,
                    started_at=now_et,
                )
                self.journal.append(
                    "research.news_deferral",
                    status="deferred",
                    reason="analysis_busy",
                    window_key=window_key,
                    deferred_s=0.0,
                )
            deferred_s = round(
                max(
                    0.0,
                    mono_now - self._news_deferral.started_mono,
                    (now_et - self._news_deferral.started_at).total_seconds(),
                ),
                3,
            )
            await self._maybe_record_news_deferral_bound(deferred_s)
            return

        deferred_s = 0.0
        if self._news_deferral is not None:
            deferred_s = round(
                max(
                    0.0,
                    mono_now - self._news_deferral.started_mono,
                    (now_et - self._news_deferral.started_at).total_seconds(),
                ),
                3,
            )
            if not await self._maybe_record_news_deferral_bound(deferred_s):
                return

        if self._schedule_job(
            "live_news", window_key, self._run_news_slot, timeout=NEWS_JOB_TIMEOUT_SECONDS,
        ):
            self._last_news_at = now_et
            if self._news_deferral is not None:
                self.journal.append(
                    "research.news_deferral",
                    status="launched",
                    reason="analysis_ready",
                    first_window=self._news_deferral.first_window,
                    window_key=window_key,
                    deferred_s=deferred_s,
                )
                self._news_deferral = None

    def _schedule_job(self, name, window_key, callback, *, timeout, replay=True) -> bool:
        if self._shutdown or name in self._job_tasks:
            return False
        row = self.ledger.job_status(name, window_key)
        if row is not None:
            if (name == "drawdown_close" and row.status is JobStatus.FAILED
                    and row.attempts >= MAX_JOB_ATTEMPTS and row.detail.get("missed_close_streak")
                    and window_key not in self._missed_close_notices):
                # The terminal outcome is durable before alert dispatch. If a process
                # stopped between them, recover the notice, not the close or any orders.
                self._job_tasks[name] = asyncio.create_task(self._warn_missed_close(window_key, row.detail))
                return False
            if row.status in {JobStatus.DONE, JobStatus.SKIPPED} or row.attempts >= MAX_JOB_ATTEMPTS:
                return False
            if row.status is JobStatus.STARTED and not replay:
                # An external notification/order may have succeeded before the crash.
                self.ledger.finish_job(name, window_key, JobStatus.SKIPPED, detail={"reason": "interrupted"})
                if isinstance(self.alerts, AlertService):
                    self.alerts.alert_skipped_cycle(name, "interrupted; replay would risk a duplicate notification")
                return False
            if row.eligible_retry_at and row.eligible_retry_at > _now_utc():
                return False
        attempt = self.ledger.start_job(name, window_key).attempts
        self._job_tasks[name] = asyncio.create_task(
            self._run_scheduled_job(name, window_key, callback, timeout, attempt),
            name=f"stock-agent:{name}",
        )
        return True

    def _terminal_close_failure(self, window_key, detail):
        day = date.fromisoformat(window_key)
        try:
            last_applied = self._drawdown_state().last_session
        except (ValueError, StateUnavailable, sqlite3.Error):
            last_applied = None
        if last_applied == window_key:
            # The close-limit check can fail even after the drawdown record advances.
            return detail
        try:
            mark_present = any(m.session_date == day for m in self.ledger.equity_marks("close", since=day))
        except (ValueError, StateUnavailable, sqlite3.Error):
            mark_present = None
        streak = 1
        prior = self.calendar.previous_session(day)
        lower_bound = prior is None
        while prior is not None and prior.date < day:
            key = prior.date.isoformat()
            if last_applied is not None and key <= last_applied:
                break
            if last_applied is None:
                # Without a verifiable baseline, count only observed terminal
                # misses. A missing job row does not establish an earlier miss.
                try:
                    row = self.ledger.job_status("drawdown_close", key)
                except (ValueError, StateUnavailable, sqlite3.Error):
                    lower_bound = True
                    break
                if row is None or row.status is not JobStatus.FAILED or row.attempts < MAX_JOB_ATTEMPTS:
                    lower_bound = True
                    break
                saved_streak = row.detail.get("missed_close_streak")
                if type(saved_streak) is int and saved_streak > 0:
                    streak += saved_streak
                    lower_bound = bool(row.detail.get("missed_close_streak_lower_bound"))
                    break
                if row.detail.get("reason") == "close_risk_input_unverified":
                    lower_bound = True
                    break
            # When the state is readable and has a date, every later trading
            # session missed the update, including days the process did not run.
            streak += 1
            day = prior.date
            prior = self.calendar.previous_session(day)
            lower_bound = prior is None
        return {**detail, "missed_close_streak": streak, "missed_close_streak_lower_bound": lower_bound,
                "close_mark_present": mark_present}

    async def _warn_missed_close(self, window_key, detail):
        if window_key in self._missed_close_notices:
            return
        self._missed_close_notices.add(window_key)
        if detail.get("close_mark_present") is True:
            headline = "An equity mark exists, but the fall-from-peak brakes did not update."
            title = "Drawdown did not update from the close"
        elif detail.get("close_mark_present") is False:
            headline = "No trusted close was recorded today, so the fall-from-peak brakes did not update."
            title = "Trusted close not recorded"
        else:
            headline = "The bot could not confirm a trusted close or an update to the fall-from-peak brakes."
            title = "Trusted close not verified"
        cause = DRAWDOWN_CLOSE_CAUSES.get(detail.get("reason"))
        if cause is None:
            cause = DRAWDOWN_CLOSE_ERRORS.get(detail.get("error"), "The closing check could not complete")
        values = detail.get("symbols") or detail.get("unpriced_option_legs")
        names = list(dict.fromkeys(
            value for value in values if isinstance(value, str) and value.isascii()
            and 0 < len(value) <= 32 and value.replace("-", "").replace(".", "").isalnum()
        )) if isinstance(values, (list, tuple)) else []
        if names:
            cause += f" ({', '.join(names[:10])}{', plus others' if len(names) > 10 else ''})"
        count = str(detail["missed_close_streak"])
        if detail.get("missed_close_streak_lower_bound"):
            count = f"at least {count} (earlier sessions could not be verified)"
        await self._alert(
            "critical", title,
            f"{window_key}: {headline} Cause: {cause}. "
            f"Consecutive trading days with a missed drawdown update: {count}.",
            key=f"trusted-close-missed:{window_key}",
        )

    async def _run_scheduled_job(self, name, window_key, callback, timeout, attempt):
        try:
            async with asyncio.timeout(timeout):
                outcome = await callback()
            if name == "live_news" and self._shutdown:
                raise asyncio.CancelledError
            status = JobStatus(getattr(outcome, "status", JobStatus.DONE))
            intents = getattr(outcome, "intents", ())
            detail = getattr(outcome, "detail", {})
            if not isinstance(detail, Mapping):
                detail = {"reason": str(detail)[:160]}
            if name == "drawdown_close" and status is JobStatus.FAILED and attempt >= MAX_JOB_ATTEMPTS:
                detail = self._terminal_close_failure(window_key, detail)
            retry = _now_utc() + timedelta(minutes=5 * attempt) if status is JobStatus.FAILED else None
            self.ledger.finish_job(name, window_key, status, intents=intents, detail=detail, eligible_retry_at=retry)
            if status is JobStatus.SKIPPED and isinstance(self.alerts, AlertService):
                self.alerts.alert_skipped_cycle(name, str(detail.get("reason") or "schedule gate declined"))
            elif status is JobStatus.FAILED:
                if name == "drawdown_close" and detail.get("missed_close_streak"):
                    await self._warn_missed_close(window_key, detail)
                else:
                    await self._alert("warning", f"{name} {status.value}", "See the job journal for details.",
                                      key=f"job-result:{name}")
        except Exception as exc:
            detail = {"error": type(exc).__name__}
            if name == "drawdown_close" and attempt >= MAX_JOB_ATTEMPTS:
                detail = self._terminal_close_failure(window_key, detail)
            self.ledger.finish_job(name, window_key, JobStatus.FAILED,
                                   detail=detail,
                                   eligible_retry_at=_now_utc() + timedelta(minutes=5 * attempt))
            if name == "drawdown_close" and detail.get("missed_close_streak"):
                await self._warn_missed_close(window_key, detail)
            else:
                await self._report_exception(name, exc)

    async def _collect_finished_jobs(self):
        for name, task in tuple(self._job_tasks.items()):
            if task.done():
                del self._job_tasks[name]
                if not task.cancelled() and task.exception() is not None:
                    await self._alert("critical", f"{name} could not persist its outcome",
                                      type(task.exception()).__name__, key=f"job-write:{name}")

    PDT_COVERAGE_DELAY = timedelta(minutes=10)     # hook H3: close reporting goes first
    PDT_CLOSE_REPORTING = ("drawdown_close", "daily_summary")

    def _drive_pdt_coverage(self) -> None:
        """Lead PDT ruling P1 (29 Dec 2026), reviewed 30 Dec (H1-H5): after the regular close
        of today's New York session, start client.reconcile_session_close() (read-only; it
        sends nothing and writes the durable execution-coverage stamp) at most once per tick
        until it reports an AFTER-CLOSE stamp (H4) while the New York date is still that
        session's; then never again that session. IBKR session broker on a live client only.

        Not started: once shutdown began (H1); while the protection lane, the options lane
        or the execution engine has anything in flight or queued (H2); before close + 10 min,
        or while a close-drawdown or daily-summary job of today is running or still owed (H3);
        when the store already holds a qualifying after-close stamp of today (H5: after a
        restart; an unreadable store runs it). No outer timeout: every read inside is the
        client's standard request_timeout-bounded one (and it issues no clock request, J2),
        so nothing here can cancel a request mid-flight; before each of its requests it
        abandons (no stamp, retried later) once shutdown began or protective work is pending
        or running (J3). Called at the end of the tick and from the completion of this tick's
        protection task (J1), which is created every tick. It never raises into the tick."""
        try:
            if self._shutdown or not self._session_broker():
                return
            broker = self.broker
            run = getattr(broker, "reconcile_session_close", None)
            if not callable(run) or getattr(getattr(broker, "settings", None), "allow_live", None) is not True:
                return
            if "pdt-coverage" in self._job_tasks:
                return                                  # the previous attempt is still running
            from stock_agent.ibkr import pdt_gate
            now = _now_utc()
            day = now.astimezone(ET).date()
            if getattr(self, "_pdt_covered", None) == day:
                return
            try:
                close = pdt_gate.close_utc(day)
            except ValueError:                          # a closed day (outside the calendar raises BrokerError)
                return
            if now < close + self.PDT_COVERAGE_DELAY:
                return
            if self._pdt_protective_busy() or self._pdt_close_reporting_owed(now.astimezone(ET)):
                return
            stamped = getattr(broker, "session_close_stamped", None)
            if callable(stamped) and stamped(day) is True:
                self._pdt_covered = day                 # H5: already covered (e.g. before a restart)
                return
            self._job_tasks["pdt-coverage"] = asyncio.create_task(self._pdt_coverage(run, day),
                                                                   name="stock-agent:pdt-coverage")
        except Exception as exc:  # noqa: BLE001 - never raises into the scheduler tick
            self._pdt_coverage_failed(None, type(exc).__name__)

    def _pdt_after_protection(self, _task: asyncio.Task) -> None:
        """Review J1: a non-awaiting completion callback of this tick's protection task; the
        same guarded start (every guard applies). Never raises."""
        try:
            self._drive_pdt_coverage()
        except Exception:  # noqa: BLE001 - _drive_pdt_coverage already contains its own errors
            pass

    def _pdt_protective_busy(self) -> bool:
        """H2: any exit, cancel, stop placement or verification in flight or queued. Unknown = busy."""
        for task in (getattr(self, "_order_task", None), getattr(self, "_options_task", None)):
            if task is not None and not task.done():
                return True
        engine = getattr(self, "engine", None)
        if engine is not None:
            try:
                if getattr(engine, "_in_flight") or getattr(engine, "_busy"):
                    return True
            except Exception:  # noqa: BLE001
                return True
        return False

    def _pdt_close_reporting_owed(self, now_et: datetime) -> bool:
        """H3: today's close drawdown or daily summary is running, or due and not yet final
        (done, skipped or out of attempts). Unknown = owed."""
        try:
            key = now_et.date().isoformat()
            for name in self.PDT_CLOSE_REPORTING:
                if name in self._job_tasks:
                    return True
                due = self._should_send_daily_summary if name == "drawdown_close" else self._summary_ready
                if not due(now_et):
                    continue
                row = self.ledger.job_status(name, key)
                if row is None or not (row.status in {JobStatus.DONE, JobStatus.SKIPPED}
                                       or row.attempts >= MAX_JOB_ATTEMPTS):
                    return True
            return False
        except Exception:  # noqa: BLE001
            return True

    async def _pdt_coverage(self, run: Any, day: date) -> None:
        try:
            got = await run(stop=lambda: self._shutdown or self._pdt_protective_busy())   # J3
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed attempt is retried next tick
            self._pdt_coverage_failed(day, type(exc).__name__)
            return
        if got == "after_close" and _now_utc().astimezone(ET).date() == day:
            self._pdt_covered = day                      # H4: only a qualifying post-close stamp
        elif got != "after_close" and not self._shutdown:
            self._pdt_coverage_failed(day, "no after-close stamp")

    def _pdt_coverage_failed(self, day: date | None, why: str) -> None:
        """Once per session at WARNING, without figures."""
        if getattr(self, "_pdt_warned", None) == (day or _now_utc().astimezone(ET).date()):
            return
        self._pdt_warned = day or _now_utc().astimezone(ET).date()
        logger.warning("IBKR PDT session-close reconciliation did not stamp this session yet (%s); "
                       "retried every tick until the New York date changes", why)

    PROBE_MONITOR_REFRESH_S = 60.0     # risk (c): hard max between read-only re-checks

    async def _monitor_probe_stops(self) -> None:
        """Risk R1 / (a) / (c): the READ-ONLY strict probe-stop monitor, every tick, in or
        out of RTH, writable or not. A post-probe hold pages critical every tick (alert
        dedupe/rate limit applies). While the broker is down every filled probe's proof is
        invalidated (entries frozen) and pages: coverage is unverified, never skipped.
        When up, every filled probe is re-verified strictly (``engine.recheck_probe_stops
        (refresh=True)``: reads only) on each new ready generation, when the broker's
        order/fill/position event mark moved, and at least every PROBE_MONITOR_REFRESH_S
        (``time.monotonic``). It never sends, cancels or replaces anything."""
        if not self._session_broker() or self.engine is None or self._shutdown:
            return
        held = getattr(self.broker, "post_probe_hold_reason", None)
        if isinstance(held, str) and held:
            # risk on B7: the strict tri-state receipt (verified only on the client's own exactly-
            # True read-back), never the bare reason; unknown = the UNVERIFIED text
            body = None
            try:
                page = getattr(self.broker, "post_probe_hold_page", None)
                body = page() if callable(page) else None
            except Exception:  # noqa: BLE001 - unknown = unverified
                body = None
            if not isinstance(body, str) or not body.strip():
                from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
                from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
                why = page_safe_text(held, 300)
                why = why if why.strip() and why != PAGE_WITHHELD else "every write held after the probe"
                body = f"{why}. {LATCH_UNVERIFIED_TEXT}"
            await self._alert("critical", "IBKR probe: connection changed, all writes held", body,
                              key="ibkr-post-probe-held")
        generation = self._broker_read_generation()
        if generation is None:
            self._probe_monitor_generation = None
            invalidate = getattr(self.engine, "invalidate_probe_proofs", None)
            try:
                n = invalidate("IBKR is down; the stop cannot be verified") if callable(invalidate) else 0
            except Exception:  # noqa: BLE001 - unknown = page
                n = 1
            if n:
                # risk on B8 (4): the exact coverage sentence, no recovery / takeover prose
                await self._alert("critical", "IBKR probe stop unverified: broker down",
                                  "IBKR is disconnected, so the filled probe's stop cannot be verified. New "
                                  f"entries are paused. {PROBE_STOP_UNVERIFIED}",
                                  key="ibkr-probe-monitor-down")
            return
        _incident_episode_reset(getattr(self, "alerts", None), "ibkr-probe-monitor-down")   # lead M4c: observed clear (up)
        mark_fn = getattr(self.broker, "probe_event_mark", None)
        try:
            mark = mark_fn() if callable(mark_fn) else None
        except Exception:  # noqa: BLE001 - unknown = re-check
            mark = object()
        now = _systime.monotonic()
        due = (generation != self._probe_monitor_generation or mark != self._probe_monitor_mark
               or self._probe_monitor_at is None or now - self._probe_monitor_at >= self.PROBE_MONITOR_REFRESH_S)
        if not due:
            return
        # risk on 335cbf1 (4): the mark from BEFORE the proof, so an event during it re-runs next tick
        self._probe_monitor_generation, self._probe_monitor_at, self._probe_monitor_mark = generation, now, mark
        failed: str | None = None
        try:
            async with asyncio.timeout(30):
                await self.engine.recheck_probe_stops(refresh=True)
        except asyncio.CancelledError:          # risk (3): revoked BEFORE the cancellation propagates
            self._probe_monitor_invalidate("the probe stop re-check was cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - unverified coverage pages; entries stay frozen
            failed = type(exc).__name__
            self._probe_monitor_invalidate(f"the probe stop re-check did not complete ({failed})")
        else:
            if self._broker_read_generation() != generation:     # (4): a stale result is never kept
                failed = "the connection changed during it"
                self._probe_monitor_generation = None
                self._probe_monitor_invalidate("the connection changed during the probe stop re-check")
        if failed is not None:
            logger.warning("Probe stop re-check failed: %s", failed)
            await self._alert("critical", "IBKR probe stop re-check failed",
                              "The read-only probe stop check did not complete. New entries are paused. "
                              f"{PROBE_STOP_UNVERIFIED}",
                              key="ibkr-probe-monitor")
        else:
            _incident_episode_reset(getattr(self, "alerts", None), "ibkr-probe-monitor")    # lead M4c: observed clear (ok)

    def _probe_monitor_invalidate(self, why: str) -> None:
        """Risk on 335cbf1 (3): a re-check that timed out, was cancelled or went stale revokes
        every stored stop proof (KV failed + entry freeze), whatever the generation."""
        self._probe_monitor_at = None
        invalidate = getattr(self.engine, "invalidate_probe_proofs", None)
        try:
            if callable(invalidate):
                invalidate(why)
        except Exception:  # noqa: BLE001 - the page still goes; the KV read fails closed
            logger.exception("probe proof invalidation failed")

    async def _drive_order_lane(self, now: datetime):
        if self._session_broker() and self._broker_session_block(require_app_sync=False) is not None:
            return
        if (key := self._session_protection_key(now)) is not None and key != self._broker_protection_key:
            self._last_monitor_time = None
        if self._order_task is not None:
            if not self._order_task.done():
                return
            if not self._order_task.cancelled() and self._order_task.exception() is not None:
                await self._alert("warning", "Order lane did not complete",
                                  type(self._order_task.exception()).__name__, key="order-lane")
            self._order_task = None
        if (self.engine is not None and self._last_reconcile_at is not None
                and not self._shutdown and self._should_monitor(now)):
            self._last_monitor_time = now
            self._order_task = asyncio.create_task(self._run_execution_cycle(), name="stock-agent:protection")
            # PDT hook review J1: the protection task is created every tick (after the close
            # too), so the PDT attempt starts from its completion, never ahead of it
            self._order_task.add_done_callback(self._pdt_after_protection)

    def _session_protection_key(self, now: datetime) -> tuple[int, date] | None:
        if not self._session_broker() or (generation := self._broker_read_generation()) is None:
            return None
        session = self.calendar.session_on(now.date())
        if (generation == self._stock_broker_generation and session is not None
                and session.opens_at <= now < session.closes_at):
            return generation, session.date
        return None

    async def _verify_session_protection(self) -> None:
        key = self._session_protection_key(_now_et())
        if key is None or key == self._broker_protection_key:
            return
        if not (await self.market_gate("protection")).allowed or key != self._session_protection_key(_now_et()):
            return
        try:
            async with asyncio.timeout(15):
                report = await self.engine.verify_protection()
        except Exception as exc:
            await self._alert(
                "warning", "IBKR stop verification will retry",
                f"Broker-held stop checks did not finish ({type(exc).__name__}).",
                key=f"ibkr-stop-proof:{key[0]}:{key[1]}",
            )
            return
        if not report.errors and not report.needs_write and key == self._session_protection_key(_now_et()):
            self._broker_protection_key = key

    async def _run_options_job(self):
        outcomes = await self._run_options_scan()
        if outcomes and not any(getattr(outcome, "final", True) for outcome in outcomes):
            return JobOutcome(JobStatus.FAILED, detail={"reason": "option_scan_temporarily_blocked"})
        return None

    # ── Market-move options re-scan hook (V1 restore, Part 4) ───────────

    def request_options_rescan(self, rescan_key: str, now_et: datetime | None = None) -> str:
        """Ask for one extra options entry scan this session (market-move rescan).

        Returns "queued", "already_queued", "outside_options_window", "no_options_manager",
        or the flagged desk's "session_scan_cap"/"desk_entry_frozen".
        Only persists the request, so a restart keeps it and the caller never waits on the
        options manager. The scan itself runs later as the ordinary "options" job in its own
        window (see _drive_options_rescans), with the daily scan's 180 s timeout: one options
        scan at a time, the options protection lane skipped while it runs, drained (not
        cancelled) on shutdown, never in the stock stop/order lane. Every entry rule of the
        daily scan still applies inside OptionsManager.scan: one structure per underlying,
        open-structure and max-loss budgets, cool-downs, research gate, risk check, options
        buying power, market gate. Requests never carry over to another session.
        """
        key = str(rescan_key).strip()
        if not key:
            raise ValueError("rescan_key required")
        if self.options is None:
            return OPTIONS_RESCAN_NO_MANAGER
        now_et = (now_et or _now_et()).astimezone(ET)
        if not self._options_window_open(now_et):
            return OPTIONS_RESCAN_OUTSIDE_WINDOW  # refused at both ends, never carried over (lead ruling)
        if self._desk_enabled():
            return self.nominate_options(Nomination(f"market_move:{key}", "rescan"), now_et)
        day = now_et.date().isoformat()
        state = self.ledger.risk_state_get(OPTIONS_RESCAN_STATE_KEY, {}) or {}
        keys = list(state.get("keys", ())) if state.get("session") == day else []
        if key in keys:
            return OPTIONS_RESCAN_ALREADY_QUEUED
        keys.append(key)
        self.ledger.risk_state_set(OPTIONS_RESCAN_STATE_KEY, {"session": day, "keys": keys})
        return OPTIONS_RESCAN_QUEUED

    def nominate_options(self, nomination: Nomination, now: datetime | None = None) -> str:
        """Typed, bounded ingress for flow/news/earnings; it does not authorize orders."""
        now = (now or _now_et()).astimezone(ET)
        if not self._desk_enabled() or self.options is None:
            return OPTIONS_RESCAN_NO_MANAGER
        if not self._options_window_open(now):
            return OPTIONS_RESCAN_OUTSIDE_WINDOW
        if self._shutdown or not self._desk_entry_open(now):
            return "desk_entry_frozen"
        return self._desk_schedule.enqueue(now, nomination)

    async def _reconcile_options_freeze(self) -> None:
        if self.options is None:
            return
        try:
            async with asyncio.timeout(MONITOR_TIMEOUT):
                report = await self.options.reconcile(_now_utc())
        except Exception as exc:
            self._desk_freeze_read_at = None
            await self._alert("warning", "Options freeze not reconciled", type(exc).__name__, key="options-freeze")
        else:
            self._desk_freeze_read_at = (_now_utc() if report.clean and not report.short_stock
                                         and not report.deliveries else None)

    def _drive_desk_scans(self, now: datetime) -> None:
        if (self.options is None or self._shutdown or "options" in self._job_tasks
                or not self._desk_entry_open(now) or not self._entries_enabled()):
            return
        handed_off = []
        for row in self.research_store.pending_option_ideas(now):
            idea = OptionIdea.from_payload(row)
            status = self.nominate_options(Nomination(f"research:{idea.story_id}", idea.source, idea.symbol,
                                                       idea.direction.value, idea.story_id), now)
            if status in {OPTIONS_RESCAN_QUEUED, OPTIONS_RESCAN_ALREADY_QUEUED}:
                handed_off.append(idea.story_id)
        if handed_off:
            # The durable queue owns each accepted nomination. Keeping handed-off
            # rows pending would hide newer rows behind the research query's limit.
            self.research_store.acknowledge_options(tuple(handed_off))
        bounds = self._options_window(now)
        if not bounds or (scan := self._desk_schedule.claim(now, *bounds)) is None:
            return
        self._schedule_job("options", scan.key, lambda: self._run_desk_scan(scan), timeout=SCAN_TIMEOUT,
                           replay=False)

    def _drive_desk_provider_poll(self, now: datetime) -> None:
        if (getattr(self, "_desk_provider", None) is None or self._shutdown
                or "options-provider-startup" in self._job_tasks or not self._desk_entry_open(now)
                or not self._entries_enabled() or not (window := self._options_window(now))):
            return
        slot = int((now - window[0]) // CADENCE)
        self._schedule_job("options-provider-poll", f"{now.date()}:{slot}", self._run_desk_provider_poll,
                           timeout=PROVIDER_TIMEOUT, replay=False)

    async def _run_desk_provider_poll(self) -> None:
        now = _now_et()
        if (self._shutdown or not self._desk_entry_open(now) or not self._entries_enabled()
                or not (window := self._options_window(now))):
            return
        deadline = min(_now_utc() + timedelta(seconds=PROVIDER_TIMEOUT), window[1])
        nominations = await self._desk_provider.poll(symbols=self._option_universe(), now=now, deadline=deadline)
        for nomination in islice(nominations, MAX_PENDING):
            if _now_utc() >= deadline or not self._entries_enabled():
                break
            self.nominate_options(nomination)

    async def _run_desk_scan(self, scan: Scan) -> JobOutcome:
        now = _now_et()
        if not (await self._option_order_gate("entry")).allowed:
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "desk_entry_gate"})
        candidates = tuple(n for n in scan.nominations if n.symbol is not None)
        if not candidates:
            symbols = self._desk_schedule.universe_batch(now, self._option_universe())
            event = scan.nominations[0] if scan.nominations else None
            source = event.source if event else "orats_scan"
            key = event.key if event else scan.key
            candidates = tuple(Nomination(f"{key}:{s}", "rescan" if self._native_option_data() and s == "XSP"
                                          else source, s) for s in symbols)
        evaluated = 0
        reasons: dict[str, int] = {}
        for nomination in candidates:
            if not self._desk_entry_open(_now_et()):
                break
            try:
                outcome = await self._desk_schedule.evaluate(
                    nomination.symbol, lambda: self._evaluate_desk_idea(nomination),
                )
            except TimeoutError:
                logger.warning("Options desk idea timed out")
                continue
            evaluated += outcome is not None
            if outcome is None and (provider := getattr(self, "_desk_provider", None)) is not None:
                reason = provider.scan_reason(nomination)
                reasons[reason] = reasons.get(reason, 0) + 1
        detail = {"evaluated": evaluated}
        if reasons:
            detail["no_idea_reasons"] = reasons
        return JobOutcome(JobStatus.DONE, detail=detail)

    async def _evaluate_desk_idea(self, nomination: Nomination):
        evaluate = getattr(self.options, "evaluate_idea", None)
        if evaluate is None:  # a desk flag alone must not open through the old evaluator
            return None
        deadline = _now_utc() + timedelta(seconds=IDEA_TIMEOUT)
        # Deadlines cannot outlive the exchange window; the submit gate also
        # rechecks the clock independently.
        if getattr(self, "calendar", None) is not None and (bounds := self._options_window(_now_et())):
            deadline = min(deadline, bounds[1])
        if self._desk_ideas is not None:
            ideas = tuple(islice(await self._desk_ideas(nomination, deadline=deadline), 3))
            # An empty result is an authoritative rejection, not permission
            # to route around F's proof and eligibility checks.
            return [await evaluate(idea, deadline=deadline) for idea in ideas] if ideas else None
        source = next((old for old, canonical in SOURCE_ALIASES.items()
                       if canonical == nomination.source), nomination.source)
        if source not in {"scan", "news", "research", "market_move"}:
            return None
        # Only a deployment without a typed funnel uses the manager's
        # directional adapter, which constructs and revalidates equity thesis proof.
        return await self.options.scan(
            _now_utc(), candidates=[OptionCandidate(nomination.symbol, source, nomination.story_id,
                                                      nomination.direction)],
        )

    @staticmethod
    def options_rescan_window(day: str, rescan_key: str) -> str:
        return f"{day}:rescan:{rescan_key}"

    def _options_window(self, now_et: datetime) -> tuple[datetime, datetime] | None:
        """Today's options-entry window: open + 15 min until min(15:00 ET, close - 10 min)."""
        session = self.calendar.session_on(now_et.date())
        if session is None:
            return None
        until = min(datetime.combine(now_et.date(), time(15, 0), ET), session.closes_at - timedelta(minutes=10))
        return session.opens_at + timedelta(minutes=15), until

    def _options_window_open(self, now_et: datetime) -> bool:
        window = self._options_window(now_et)
        return bool(window and self._is_market_open(now_et) and window[0] <= now_et < window[1])

    def _drive_options_rescans(self, now_et: datetime) -> None:
        """Start the next pending options re-scan when the daily scan rules allow a scan now;
        once the window has closed, journal every request that never ran as SKIPPED."""
        if self.options is None or self._shutdown:
            return
        day = now_et.date().isoformat()
        state = self.ledger.risk_state_get(OPTIONS_RESCAN_STATE_KEY, {}) or {}
        if state.get("session") != day:
            return
        pending = []
        for key in state.get("keys", ()):
            window = self.options_rescan_window(day, key)
            row = self.ledger.job_status("options", window)
            if row is not None and (row.status in {JobStatus.DONE, JobStatus.SKIPPED}
                                    or row.attempts >= MAX_JOB_ATTEMPTS):
                continue
            pending.append((window, row))
        if not pending:
            return
        window_bounds = self._options_window(now_et)
        if window_bounds is not None and now_et < window_bounds[0]:
            return  # requests are only accepted inside the window; nothing can be pending yet
        if window_bounds is None or now_et >= window_bounds[1]:
            if "options" in self._job_tasks:
                return  # never mark a re-scan while an options job is still running
            for window, row in pending:  # the window has closed for today
                if row is None:
                    self.ledger.start_job("options", window)
                self.ledger.finish_job("options", window, JobStatus.SKIPPED,
                                       detail={"reason": OPTIONS_RESCAN_OUTSIDE_WINDOW})
                logger.info("Options re-scan %s skipped: %s", window, OPTIONS_RESCAN_OUTSIDE_WINDOW)
            return
        if "options" in self._job_tasks or not self._should_run_options_scan(now_et):
            return
        window, row = pending[0]
        if row is not None and row.eligible_retry_at and row.eligible_retry_at > _now_utc():
            return  # keep order: a retrying re-scan is not overtaken by a later one
        self._schedule_job("options", window, self._run_options_job, timeout=180)

    async def _drive_options_monitor(self, now: datetime):
        if self._session_broker() and self._broker_session_block(require_app_sync=False) is not None:
            return
        if self._options_task is not None:
            if not self._options_task.done():
                return
            if not self._options_task.cancelled() and self._options_task.exception() is not None:
                await self._alert("warning", "Option protection did not complete",
                                  type(self._options_task.exception()).__name__, key="options-monitor")
        if (self._desk_enabled() or "options" not in self._job_tasks) and not self._shutdown:
            self._options_task = asyncio.create_task(
                self._run_options_lane(now), name="stock-agent:options-protection",
            )
        else:
            self._options_task = None

    async def _run_options_lane(self, now: datetime):
        if self._desk_enabled():
            try:
                async with asyncio.timeout(MONITOR_TIMEOUT):
                    await self._check_options_positions()
            finally:
                # A confirmed close may have been recorded before a later monitor error.
                self._review_options_stages(_now_utc())
            return
        await self._check_options_positions()
        if not self._entries_enabled():
            return
        ideas = [OptionIdea.from_payload(row) for row in self.research_store.pending_option_ideas(now)]
        ideas = [idea for idea in ideas if idea.source != "owner" or self._owner_option_stock_ready(idea, now)]
        if not ideas:
            return
        if not (await self.market_gate("entry")).allowed:
            return
        ideas = [idea for idea in ideas if idea.source != "owner" or self._owner_option_stock_ready(idea, now)]
        if not ideas:
            return
        candidates = [OptionCandidate(idea.symbol, source=getattr(idea, "source", "news"), story_id=idea.story_id,
                                      direction_hint=idea.direction.value,
                                      **({"thesis_id": idea.thesis_id,
                                          "owner_directive_added": idea.owner_directive_added}
                                         if idea.source == "owner" else {})) for idea in ideas]
        await self.options.scan(_now_utc(), candidates=candidates)
        handled = self.options.handled_story_ids(idea.story_id for idea in ideas)
        if handled:
            self.research_store.acknowledge_options(tuple(sorted(handled)))

    def _owner_option_stock_ready(self, idea: OptionIdea, now: datetime) -> bool:
        session_date = now.astimezone(ET).date()
        symbol, generation = idea.symbol, idea.owner_directive_added
        if not isinstance(generation, str) or self.ledger.owner_directive_held(symbol, session_date):
            return False
        iso_date = session_date.isoformat()
        if self.research_store.has_waiting_owner_buy(symbol, iso_date, now, generation=generation):
            return False
        if self.research_store.has_unqueued_owner_buy(symbol, iso_date, generation, now):
            return False
        try:
            added = date.fromisoformat(generation)
        except ValueError:
            return False
        return not self.ledger.owner_stock_attempt_in_progress(symbol, added, session_date)

    async def _run_execution_cycle(self):
        if not self._engine_resumed:
            try:
                await self._resume_execution()
            except TimeoutError:
                await self._alert("warning", "Order recovery is still pending",
                                  "Existing protection remains in place; new entries are blocked.",
                                  key="order-resume")
                return
        if self._shutdown:
            return
        await self._verify_session_protection()
        try:      # risk (c): durable, every cycle and so every boot; never blocks exits
            await self.engine.recheck_probe_stops()
        except Exception as exc:  # noqa: BLE001 - the ledger state still blocks entries
            # risk on B8 (4): the exact coverage sentence, never the bare exception text
            logger.warning("Probe stop check failed: %s", type(exc).__name__)
            await self._alert("critical", "IBKR probe stop check failed",
                              f"The probe stop check did not complete. New entries stay blocked. "
                              f"{PROBE_STOP_UNVERIFIED}", key="ibkr-probe-recheck")
        else:
            _incident_episode_reset(getattr(self, "alerts", None), "ibkr-probe-recheck")    # lead M4c: observed clear (ok)
        await self._maybe_send_probe()
        try:
            async with asyncio.timeout(8):
                await self._queue_delivery_trims(_now_et())
        except Exception as exc:
            await self._alert("warning", "Option delivery risk check did not complete",
                              type(exc).__name__, key="option-delivery-check")
        await self._run_market_monitoring()
        if self.engine.normalised and not self._normalised:
            self._normalised = await self._reconcile_scheduler("normalise completed")

    async def _maybe_send_probe(self):
        """P2: at IBKR stage 1 the ExecutionEngine sends the operator-approved one-share
        probe through the ordinary lifecycle (ledger intent, fill, immediate GTC stop,
        alerts); no ticket = no-op. The quote is the live book on exactly the configured
        feed. Any send attempt re-arms the session's broker-stop verification."""
        prepare = getattr(self.broker, "prepare_probe", None)
        book = getattr(self.prices, "probe_book", None)
        if prepare is None or book is None or not self._session_broker() or not self._entries_enabled():
            return
        try:
            got = await self.engine.run_ibkr_probe(book)
        except Exception as exc:  # noqa: BLE001 - reported, never retried blindly
            self._broker_protection_key = None     # risk (4): it may have reached IBKR; never "not sent"
            # risk on B8 (4): only a positively pre-handoff failure (probe_handed() exactly False)
            # keeps the ordinary key; a possible handoff is a family page with the coverage sentence
            try:
                handed = getattr(self.broker, "probe_handed", None)   # Risk 7 (B11): lookup guarded too
                pre_handoff = callable(handed) and handed() is False
            except Exception:  # noqa: BLE001 - unknown = it may be at IBKR
                pre_handoff = False
            if not pre_handoff:
                # R-H (B12): the same all-writes latch FIRST (hold only), then the page
                try:
                    self.engine.hold_for_unknown_probe(f"the probe attempt failed after a possible handoff "
                                                       f"({type(exc).__name__})")
                except Exception:  # noqa: BLE001 - the page below still goes; logged
                    logger.exception("all-writes hold request after a probe failure failed")
                logger.warning("Probe attempt failed after a possible handoff: %s", type(exc).__name__)
                await self._alert("critical", "IBKR stage 1 probe outcome unknown",
                                  "The probe attempt failed and may have reached IBKR. "
                                  f"New entries stay frozen. {PROBE_STOP_UNVERIFIED}",
                                  key="ibkr-probe-send-unknown")
                return
            await self._alert("critical", "IBKR stage 1 probe attempt failed",
                              f"{_exc_text(exc)}. If it reached IBKR it is resolved every tick and "
                              "new entries stay frozen until its stop is proven; check IBKR.",
                              key="ibkr-probe-send")
            return
        if got is None:
            return
        self._broker_protection_key = None
        if got.filled_qty > 0:
            await self._alert("info", "IBKR stage 1 probe filled",
                              f"{got.symbol}: {got.filled_qty:g} at {got.avg_price} (the bot's probe; "
                              "broker identity in the server journal).",
                              key=f"ibkr-probe-filled:{got.intent_id}")

    async def _resume_execution(self):
        async with asyncio.timeout(30):
            await self.engine.resume()
        self._engine_resumed = True
        if self._reconciled:
            self._normalised = self.engine.normalised

    # ── Schedule checks ──────────────────────────────────────────────

    def _should_run_macro_check(self, now_et: datetime) -> bool:
        return self._in_preopen(now_et, start_minutes=180, end_minutes=120)

    def _should_run_options_scan(self, now_et: datetime) -> bool:
        if (self.options is None or "catchup" in self._job_tasks
                or not self._entries_enabled() or not self._is_market_open(now_et)):
            return False
        session = self.calendar.session_on(now_et.date())
        if session is None or (self._options_task is not None and not self._options_task.done()):
            return False
        until = min(datetime.combine(now_et.date(), time(15, 0), ET), session.closes_at - timedelta(minutes=10))
        return session.opens_at + timedelta(minutes=15) <= now_et < until

    def _should_send_morning_brief(self, now_et: datetime) -> bool:
        session = self.calendar.session_on(now_et.date())
        return bool(session and session.opens_at - timedelta(minutes=75) <= now_et <
                    session.opens_at + timedelta(hours=1))

    def _should_run_weekly(self, now_et: datetime) -> bool:
        return self._research_window(now_et, "weekly")

    def _should_run_midweek(self, now_et: datetime) -> bool:
        return self._research_window(now_et, "midweek")

    def _should_run_daily_prescan(self, now_et: datetime) -> bool:
        return self._in_preopen(now_et, start_minutes=90, end_minutes=30)

    def _should_run_earnings_check(self, now_et: datetime) -> bool:
        return self.config.EARNINGS_CHECK_ENABLED and self._in_preopen(now_et, start_minutes=150, end_minutes=90)

    def _is_market_open(self, now_et: datetime) -> bool:
        return self.calendar.is_open(now_et)

    def _should_monitor(self, now_et: datetime) -> bool:
        if self._last_monitor_time is None:
            return True
        elapsed = now_et.timestamp() - self._last_monitor_time.timestamp()
        return elapsed >= TICK_SECONDS or elapsed < 0

    def _should_send_daily_summary(self, now_et: datetime) -> bool:
        session = self.calendar.session_on(now_et.date())
        return bool(session and now_et >= session.closes_at + timedelta(minutes=5))

    def _in_preopen(self, now_et: datetime, *, start_minutes: int, end_minutes: int) -> bool:
        session = self.calendar.session_on(now_et.date())
        return bool(session and session.opens_at - timedelta(minutes=start_minutes) <= now_et <
                    session.opens_at - timedelta(minutes=end_minutes))

    def _research_anchor(self, now_et: datetime, job: str):
        weekday = self.config.WEEKLY_ANALYSIS_DAY if job == "weekly" else self.config.MIDWEEK_ANALYSIS_DAY
        return now_et.date() - timedelta(days=(now_et.weekday() - weekday) % 7)

    def _research_week_key(self, now_et: datetime, job: str) -> str:
        return self._research_anchor(now_et, job).isoformat()

    def _research_window(self, now_et: datetime, job: str) -> bool:
        anchor = self._research_anchor(now_et, job)
        if now_et.date() == anchor:
            return 18 <= now_et.hour < 21
        next_session = self.calendar.next_session(anchor)
        return bool(next_session and next_session.date == now_et.date() and
                    self._in_preopen(now_et, start_minutes=180, end_minutes=30))

    def _schedule_entry_handoff(self, now: datetime) -> None:
        due = getattr(self.research, "entry_handoff_due", None)
        if self._reconciled and due is not None and due(now):
            slot = int(now.timestamp()) // 30
            self._schedule_job("entry_handoff", f"{now.date()}:{slot}",
                               self.research.run_entry_handoff, timeout=65)

    def _schedule_research_catchup(self, now: datetime) -> None:
        fresh = getattr(self.research, "has_fresh_thesis_set", None)
        if (fresh is None or not self._reconciled
                or any(name in self._job_tasks for name in ("catchup", "weekly", "midweek", "prescan"))):
            return
        in_session = self._is_market_open(now)
        if not in_session and not self._in_preopen(now, start_minutes=180, end_minutes=0):
            return
        session = self.calendar.session_on(now.date())
        if session is None or (in_session and now >= session.closes_at - timedelta(minutes=10)):
            return
        if fresh(_now_utc()):
            return
        phase = "regular" if in_session else "preopen"
        self._schedule_job("catchup", f"{session.date}:{phase}",
                           lambda: self._run_research_catchup(phase), timeout=1500)

    async def _run_research_catchup(self, phase: str):
        if phase == "regular":
            # Regime observation can only raise the floor and never places orders.
            try:
                async with asyncio.timeout(15):
                    await self._check_for_market_event()
            except Exception as exc:
                await self._report_exception("Catch-up regime observation", exc)
        return await self.research.run("weekly", work_scope=f"catchup-{phase}")

    # ── Weekly analysis ──────────────────────────────────────────────

    async def _run_macro_check(self):
        """Run macro conditions check and post brief to Discord."""
        try:
            now = _now_et()
            self._macro_check_done_today = now.strftime("%Y-%m-%d")

            snapshot = await self.macro.check_conditions()

            # Post macro brief to Discord
            embed = self.macro.format_discord_brief(snapshot)
            await self.discord.send_embed(self.discord.channels.get("macro", ""), embed)

            # If regime changed, also post to announcements
            if snapshot.regime_changed:
                regime_name = snapshot.regime.replace('_', ' ').title()
                prev_name = snapshot.previous_regime.replace('_', ' ').title()
                await self.discord.send_embed(
                    self.discord.channels.get("announcements", ""),
                    {
                        "title": "\u26a1 Market Regime Change",
                        "description": (
                            f"Regime shifted from **{prev_name}** to **{regime_name}**\n\n"
                            f"{snapshot.regime_description}"
                        ),
                        "color": 0xF59E0B,
                        "fields": [{"name": "Signals", "value": "\n".join(f"\u2022 {s}" for s in snapshot.signals[:8]) or "None", "inline": False}],
                    },
                )

            logger.info(
                "Macro check complete: regime=%s, score=%d, signals=%d",
                snapshot.regime, snapshot.regime_score, len(snapshot.signals),
            )

        except Exception as e:
            logger.exception("Macro check failed: %s", e)

    async def _run_weekly_analysis(self):
        return await self._run_research("weekly")

    async def _run_midweek_analysis(self):
        return await self._run_research("midweek")

    def _prescan_launch(self) -> tuple[_PrescanLaunch | None, float]:
        started = asyncio.get_running_loop().time()
        now = _now_et()
        session = self.calendar.session_on(now.date())
        runtime = prescan_runtime_seconds(now, session.opens_at) if session is not None else 0.0
        if session is None or runtime <= 0:
            return None, 0.0
        return _PrescanLaunch(session, (started + runtime, now + timedelta(seconds=runtime))), runtime

    async def _run_daily_prescan(self, launch: _PrescanLaunch | None = None):
        if launch is None:
            launch, _ = self._prescan_launch()
        now = _now_et()
        session = self.calendar.session_on(now.date())
        if (launch is None or session is None or session != launch.session or now >= session.opens_at
                or now >= launch.deadline[1] or asyncio.get_running_loop().time() >= launch.deadline[0]):
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "prescan_dispatch_cutoff", "deferred": 1})
        if self.research is None:
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "research_not_configured"})
        async with asyncio.timeout_at(launch.deadline[0]):
            return await self.research.run("prescan", prescan_deadline=launch.deadline)

    async def _run_earnings_reactive(self):
        return await self._run_research("earnings")

    async def _run_held_news_check(self, snapshot=None):
        return await self._run_research("news", snapshot)

    async def _run_research(self, kind, snapshot=None):
        research = getattr(self, "research", None)
        if research is None:
            from stock_agent.ledger import JobStatus
            from stock_agent.research_pipeline import JobOutcome

            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "research_not_configured"})
        return await research.run(kind, snapshot)

    # ── Market monitoring ────────────────────────────────────────────

    async def _run_market_monitoring(self):
        """Broker safety and queued orders: engine.monitor_tick only (clean-up,
        resolve accepted orders, cover any short, one broker stop per long,
        queued exits then entries). No software stop sell, no legacy APIs; the
        research hook is dispatched separately by the execution cycle."""
        self._last_monitor_time = _now_et()
        if self.engine is None:
            logger.error("Execution engine not wired; no monitoring")
            return None
        return await self.engine.monitor_tick()

    def _should_check_events(self) -> bool:
        now = _now_et()
        return self._is_market_open(now) and (
            self._last_news_at is None or now.timestamp() - self._last_news_at.timestamp() >= NEWS_SECONDS
        )

    def _should_check_regime(self) -> bool:
        now = _now_et()
        return self._is_market_open(now) and (
            self._last_regime_at is None or now.timestamp() - self._last_regime_at.timestamp() >= NEWS_SECONDS
        )

    # ── Daily summary ────────────────────────────────────────────────

    def _flush_blocked_buy_overflow(self, now_et: datetime) -> None:
        """Emit session blocked-buy overflow once after close and handoff completion (or on rollover)."""
        alerts_obj = getattr(self, "alerts", None)
        flush_fn = getattr(alerts_obj, "flush_blocked_buy_overflow", None)
        if not callable(flush_fn):
            return

        today = now_et.date()
        cal = getattr(self, "calendar", None)
        session = cal.session_on(today) if cal is not None else None
        if session is not None and now_et >= session.closes_at:
            closed_cutoff = today.isoformat()
        else:
            closed_cutoff = (today - timedelta(days=1)).isoformat()

        store_obj = getattr(self, "store", None)
        last_swept = getattr(self, "_blocked_buy_swept_through", None)
        if last_swept is None:
            kv_get = getattr(store_obj, "kv_get", None)
            if callable(kv_get):
                try:
                    raw_swept = kv_get("alerts.blocked_buy_swept_through")
                except Exception as exc:
                    logger.debug("Could not read blocked-buy sweep marker (%s)", type(exc).__name__)
                    return
            else:
                raw_swept = ""
            last_swept = str(raw_swept or "")[:10]
            self._blocked_buy_swept_through = last_swept

        blocked_map = getattr(alerts_obj, "blocked_buys", None) or {}
        needs_overflow_flush = any(
            int(st.get("overflow_count", 0) or 0) > 0 and not bool(st.get("overflow_emitted", False))
            for day_k, st in blocked_map.items()
            if isinstance(st, dict) and str(day_k)[:10] <= closed_cutoff
        )
        needs_ledger_sweep = bool(closed_cutoff > last_swept)
        if not needs_ledger_sweep and not needs_overflow_flush:
            return

        # Defer both current-close and prior-rollover flushes until any running or due entry_handoff finishes.
        job_tasks = getattr(self, "_job_tasks", None) or {}
        if "entry_handoff" in job_tasks:
            return
        research_obj = getattr(self, "research", None)
        due_fn = getattr(research_obj, "entry_handoff_due", None)
        if callable(due_fn):
            try:
                if due_fn(_now_utc()):
                    return
            except Exception:
                return

        if needs_ledger_sweep:
            if not StockAgentScheduler._sweep_closed_expired_buys(
                self,
                today=today,
                last_swept=last_swept,
                closed_cutoff=closed_cutoff,
            ):
                return
            self._blocked_buy_swept_through = closed_cutoff
            kv_set = getattr(store_obj, "kv_set", None)
            if callable(kv_set):
                try:
                    kv_set("alerts.blocked_buy_swept_through", closed_cutoff)
                except Exception as exc:
                    logger.debug("Could not persist blocked-buy sweep marker (%s)", type(exc).__name__)

        try:
            next_after_closed = (date.fromisoformat(closed_cutoff) + timedelta(days=1)).isoformat()
            flush_fn(before_session=next_after_closed)
        except Exception as exc:
            logger.debug("Session blocked-buy overflow flush skipped (%s)", type(exc).__name__)

    def _sweep_closed_expired_buys(self, *, today: date, last_swept: str, closed_cutoff: str) -> bool:
        alerts_obj = getattr(self, "alerts", None)
        alert_blocked_fn = getattr(alerts_obj, "alert_blocked_buy", None)
        ledger_obj = getattr(self, "ledger", None)
        if not callable(alert_blocked_fn) or ledger_obj is None:
            return True

        retention_floor = (today - timedelta(days=14)).isoformat()
        if last_swept and len(last_swept) == 10:
            try:
                after_last = (date.fromisoformat(last_swept) + timedelta(days=1)).isoformat()
                min_day = max(retention_floor, after_last)
            except ValueError:
                min_day = retention_floor
        else:
            min_day = retention_floor
        if min_day > closed_cutoff:
            return True

        try:
            expire_fn = getattr(ledger_obj, "expire_intents", None)
            if callable(expire_fn):
                expire_fn(_now_utc())

            ledger_store = getattr(ledger_obj, "store", None)
            query_fn = getattr(ledger_store, "query", None)
            if callable(query_fn):
                rows = query_fn(
                    "SELECT symbol, session_date, last_error FROM order_intents "
                    "WHERE status='expired' AND side='buy' AND kind != 'cover' "
                    "AND COALESCE(job, '') != 'open_handoff' "
                    "AND session_date >= ? AND session_date <= ? "
                    "ORDER BY created_at",
                    (min_day, closed_cutoff),
                )
                for r in rows:
                    alert_blocked_fn(
                        str(r["symbol"]),
                        "intent_expired",
                        str(r["last_error"] or ""),
                        session_date=str(r["session_date"])[:10],
                    )
                return True

            list_fn = getattr(ledger_obj, "list_intents", None)
            if callable(list_fn):
                for it in list_fn(["expired"]):
                    side = str(getattr(it.side, "value", it.side) or "").lower()
                    if side != "buy" or getattr(it, "job", None) == "open_handoff":
                        continue
                    it_day = str(it.session_date)[:10] if getattr(it, "session_date", None) else ""
                    if min_day <= it_day <= closed_cutoff:
                        alert_blocked_fn(
                            it.symbol,
                            "intent_expired",
                            str(getattr(it, "last_error", "") or ""),
                            session_date=it_day,
                        )
            return True
        except Exception as exc:
            logger.debug("Expired buy alert sweep skipped (%s)", type(exc).__name__)
            return False

    async def _send_daily_summary(self):
        """End-of-day summary (plus weekly scorecard on the last exchange session of the week)."""
        try:
            from stock_agent.reporting import ReportBuilder, _safe_report_reason

            now = _now_et()
            day_key = now.strftime("%Y-%m-%d")
            self._daily_summary_sent_today = day_key
            snap = self.ledger.last_snapshot() if self.ledger is not None else None
            snap_stale = (
                snap is None
                or snap.as_of.astimezone(ET).date() != now.date()
                or (now - snap.as_of.astimezone(ET)) > timedelta(minutes=15)
            )
            if snap_stale and self.ledger is not None and hasattr(self.ledger, "refresh"):
                try:
                    snap = await self.ledger.refresh("daily_summary")
                except Exception as exc:
                    logger.warning("Daily summary refresh fallback failed (%s)", type(exc).__name__)

            raw_cr = getattr(self, "_last_close_report", None)
            close_report = raw_cr if getattr(raw_cr, "session_date", None) == now.date() else None
            entry_locks = None
            lock_fn = getattr(self, "get_entry_locks", None)
            if callable(lock_fn):
                try:
                    entry_locks = lock_fn()
                except Exception as exc:
                    logger.warning("Could not read scheduler entry locks (%s)", type(exc).__name__)

            builder = ReportBuilder(
                self.config,
                ledger=self.ledger,
                price_service=getattr(self, "prices", None),
                health_registry=getattr(self, "health", None),
                options_store=getattr(self, "options_store", None),
                options_ledger=getattr(self, "options_ledger", None),
                calendar=getattr(self, "calendar", None),
                research_store=getattr(self, "research_store", None),
                options_recovery_line=_options_recovery_line(self),
                clock=_now_utc,
            )

            daily_status = "skipped"
            try:
                embeds = await builder.build_daily_summary(
                    snapshot=snap,
                    close_report=close_report,
                    as_of=now,
                    entry_locks=entry_locks,
                )
                if self.alerts is not None:
                    enq = self.alerts.alert(
                        "info",
                        f"Daily Summary — {day_key}",
                        "",
                        key=f"daily_summary:{day_key}",
                        channel_key="daily_pnl",
                        embeds=embeds,
                    )
                    daily_status = "enqueued" if enq else "suppressed"
                elif self.discord is not None:
                    ch = self.discord.channels.get("daily_pnl") or self.discord.channels.get("announcements", "")
                    if ch:
                        ok = await self.discord._send_multi_embed(ch, embeds)
                        daily_status = "delivered" if ok else "delivery_failed"
            except Exception as e:
                daily_status = f"degraded:{type(e).__name__}"
                reason = _safe_report_reason(e, self.config)
                logger.error("Daily summary failed (%s)", type(e).__name__)
                fallback_embeds = [
                    {
                        "title": f"📊 Daily Summary — {day_key}",
                        "description": f"report unavailable: {reason}",
                        "color": 0xEF4444,
                    }
                ]
                try:
                    if self.alerts is not None:
                        self.alerts.alert(
                            "warning",
                            f"Daily Summary — {day_key}",
                            f"report unavailable: {reason}",
                            key=f"daily_summary_unavailable:{day_key}",
                            channel_key="daily_pnl",
                            embeds=fallback_embeds,
                        )
                    elif self.discord is not None:
                        ch = self.discord.channels.get("daily_pnl") or self.discord.channels.get("announcements", "")
                        if ch:
                            await self.discord._send_multi_embed(ch, fallback_embeds)
                except Exception as alert_err:
                    logger.warning("Daily summary fallback alert failed (%s)", type(alert_err).__name__)

            # Emit the weekly paper-test scorecard on Friday (or if Friday is a holiday, Thursday)
            is_week_end = now.weekday() == 4
            cal = getattr(self, "calendar", None)
            if not is_week_end and now.weekday() == 3 and cal is not None:
                try:
                    is_week_end = cal.session_on(now.date() + timedelta(days=1)) is None
                except Exception:
                    is_week_end = False

            if is_week_end:
                try:
                    wk_embeds, _ = await builder.build_weekly_scorecard(
                        snapshot=snap,
                        as_of=now,
                        entry_locks=entry_locks,
                    )
                    if wk_embeds and cal is not None and hasattr(cal, "session_on"):
                        try:
                            sess = cal.session_on(now.date())
                            if sess is not None and now < sess.closes_at.astimezone(ET) + timedelta(minutes=16):
                                wk_embeds[0] = dict(wk_embeds[0])
                                wk_embeds[0]["description"] = (
                                    str(wk_embeds[0].get("description") or "")
                                    + " Note: generated before post-close shadow replay (+16m) window completed."
                                ).strip()
                        except Exception:
                            pass
                    if self.alerts is not None:
                        self.alerts.alert(
                            "info",
                            f"Weekly Scorecard — {day_key}",
                            "",
                            key=f"weekly_scorecard:{now.strftime('%Y-%W')}",
                            channel_key="daily_pnl",
                            embeds=wk_embeds,
                        )
                    elif self.discord is not None:
                        ch = self.discord.channels.get("daily_pnl") or self.discord.channels.get("announcements", "")
                        if ch:
                            await self.discord._send_multi_embed(ch, wk_embeds)
                except Exception as wk_err:
                    reason = _safe_report_reason(wk_err, self.config)
                    logger.error("Weekly scorecard failed (%s)", type(wk_err).__name__)
                    wk_fallback = [
                        {
                            "title": f"📈 Weekly Scorecard — {day_key}",
                            "description": f"report unavailable: {reason}",
                            "color": 0xEF4444,
                        }
                    ]
                    try:
                        if self.alerts is not None:
                            self.alerts.alert(
                                "warning",
                                f"Weekly Scorecard — {day_key}",
                                f"report unavailable: {reason}",
                                key=f"weekly_scorecard_unavailable:{now.strftime('%Y-%W')}",
                                channel_key="daily_pnl",
                                embeds=wk_fallback,
                            )
                        elif self.discord is not None:
                            ch = self.discord.channels.get("daily_pnl") or self.discord.channels.get("announcements", "")
                            if ch:
                                await self.discord._send_multi_embed(ch, wk_fallback)
                    except Exception as alert_err:
                        logger.warning("Weekly scorecard fallback alert failed (%s)", type(alert_err).__name__)

            if isinstance(self.alerts, AlertService):
                from stock_agent.options_reporting import options_v2_enabled

                if options_v2_enabled(self.config):
                    await self._queue_options_close_reports(builder, snap, now, week_end=is_week_end)
            if self.alerts is not None:
                try:
                    self._flush_blocked_buy_overflow(now)
                    sent = await self.alerts.flush()
                    logger.info(
                        "Daily summary outcome=%s (outbox flushed=%s)",
                        daily_status,
                        sent,
                    )
                except Exception as flush_err:
                    logger.warning("Daily summary outbox flush failed (%s)", type(flush_err).__name__)
            else:
                logger.info("Daily summary outcome=%s", daily_status)
        except Exception as outer_err:
            logger.error("Daily summary outer guard caught %s", type(outer_err).__name__)

    async def _queue_options_close_reports(self, builder, snapshot, now: datetime, *, week_end: bool) -> None:
        day = now.date()
        for flush, kwargs in (
            (self.alerts.flush_options_card_batch, {"force": True}),
            (self.alerts.flush_blocked_option_overflow, {}),
        ):
            try:
                flush(day, **kwargs)
            except Exception as exc:
                logger.warning("Options close card flush incomplete: %s", type(exc).__name__)
        try:
            async with asyncio.timeout(8):
                embeds, _ = await builder.build_daily_options_brief(snapshot=snapshot, session_date=day)
            if embeds:
                self.alerts.alert("info", f"Daily Options Brief: {day}", "", key=f"daily_options_brief:{day}",
                                  channel_key="options:daily_pnl", embeds=embeds)
        except Exception as exc:
            logger.warning("Daily options brief unavailable: %s", type(exc).__name__)
        if week_end:
            try:
                grade = self._options_report_quote_grade()
                options_ledger = getattr(self, "options_ledger", None)
                review_context = {}
                if self._desk_enabled() and options_ledger is not None:
                    if acknowledged := acknowledged_breach_ids(options_ledger):
                        review_context["acknowledged_breach_ids"] = acknowledged
                async with asyncio.timeout(8):
                    embeds, score = await builder.build_weekly_options_scorecard(
                        as_of_date=day, quote_grade=grade, **review_context,
                    )
                if self._desk_enabled() and options_ledger is not None:
                    try:
                        apply_weekly_stage_decisions(options_ledger, self.calendar, day, score)
                    except Exception as exc:
                        logger.warning("R6 options stage review incomplete: %s", type(exc).__name__)
                if embeds:
                    self.alerts.alert("info", f"Weekly Options Scorecard: {day}", "",
                                      key=f"weekly_options_scorecard:{now.strftime('%Y-%W')}",
                                      channel_key="options:weekly_eli5", embeds=embeds)
            except Exception as exc:
                logger.warning("Weekly options scorecard unavailable: %s", type(exc).__name__)

    def _alert_r6_max_loss(self, family: str, structure_id: str) -> bool:
        return self.alerts.alert(
            "critical", "Options loss exceeded certified maximum",
            f"Trade {structure_id} in {family} exceeded 1.05× certified maximum loss. "
            "This family cannot open new trades until explicit operator override; exits remain active.",
            key=f"options-r6-max-loss:{structure_id}", channel_key="options:risk", mirror_telegram=True,
        )

    def _review_options_stages(self, now: datetime) -> None:
        if not self._desk_enabled() or (ledger := getattr(self, "options_ledger", None)) is None:
            return
        try:
            apply_certified_loss_holds(ledger, ledger.certified_loss_breaches(), on_bug=self._alert_r6_max_loss)
            release_review_pauses(ledger, self.calendar, now)
        except Exception as exc:
            # Do not lift a temporary hold when the certified-loss sweep failed.
            logger.warning("R6 options stage maintenance incomplete: %s", type(exc).__name__)

    async def _run_options_scan(self):
        """Once-per-session options entry scan via OptionsManager.

        The manager owns everything else: mode, market gate, research gate,
        risk, sizing, the write-ahead book and confirmed orders. Without a
        manager no options orders are placed (the legacy path is not used).
        Returns the manager's ScanOutcomes; exceptions propagate to the caller,
        which records the job status and retries.
        """
        now = _now_utc()
        if self.options is None:
            logger.warning("Options scan skipped: no OptionsManager wired")
            return []
        outcomes = await self.options.scan(now)
        self._options_scan_done_today = now.astimezone(ET).strftime("%Y-%m-%d")
        opened = [o for o in outcomes if getattr(o, "opened", None)]
        logger.info("Options scan: %d candidates, %d opened", len(outcomes), len(opened))
        return outcomes

    async def _check_options_positions(self):
        """Exit manager and repair pass: reconcile with the broker, then apply
        exits (T-2 time exit, targets, thesis break, ex-dividend) and repairs.
        Returns the MonitorOutcome; exceptions propagate to the caller."""
        if self.options is None:
            return None
        out = await self.options.monitor(_now_utc())
        self._record_exit_deadline_health()
        return out

    def _record_exit_deadline_health(self) -> None:
        """Surface unfilled urgent deadline closes (capped event/expiry exits) in health."""
        breaches_of = getattr(self.options, "exit_deadline_breaches", None)
        record = getattr(getattr(self, "health", None), "record_options_health", None)
        if not callable(breaches_of) or not callable(record):
            return
        try:
            breaches = breaches_of()
            if not isinstance(breaches, dict):
                return
            summary = "; ".join(f"{sid}: {why}" for sid, why in sorted(breaches.items()))
            record("options_desk", "exit_deadline", "unhealthy" if breaches else "healthy",
                   summary=summary or "no unfilled deadline exits")
        except Exception:
            logger.exception("Options exit-deadline health update failed")

    async def _check_for_market_event(self):
        """A healthy regime change can alert, but cannot open a trade job."""
        research = getattr(self, "research", None)
        if research is None:
            return
        change = await research.observe_regime()
        if change is not None:
            before, after = change
            await self._alert(
                "warning", "Market regime changed", f"{before} to {after}; no trade triggered",
                key=f"market_regime_{before}_{after}",
            )

    def _schedule_market_move_sample(self, now: datetime) -> None:
        if self.research is None:
            return
        session = self.calendar.session_on(now.date())
        if session is None or not session.opens_at <= now < session.closes_at:
            return
        slot, offset = divmod(int((now - session.opens_at).total_seconds()), MARKET_MOVE_SLOT_SECONDS)
        # Allow the opening print and normal scheduler jitter, but don't use
        # a mid-slot restart as if it were a regularly spaced observation.
        if not 30 <= offset < 300:
            return
        started_at = session.opens_at + timedelta(seconds=slot * MARKET_MOVE_SLOT_SECONDS)
        latest = self.store.kv_get(MARKET_MOVE_STATE_KEY) or {}
        eligible_at = market_move.cooldown_until(latest) if latest.get("session") == str(session.date) else None
        deadline = started_at + timedelta(minutes=3)
        if eligible_at is not None and eligible_at > started_at:
            if now < eligible_at:
                # The prior claim may have landed later within its 30-minute
                # window. Wait, then read fresh inputs at this slot rather
                # than consuming a crossing while still in the cooldown.
                return
            deadline = max(deadline, eligible_at + timedelta(seconds=2 * TICK_SECONDS))
        if now >= deadline:
            return
        self._schedule_job("market_move_sample", f"{session.date}:{slot}",
                           lambda: self._run_market_move_sample(session, slot), timeout=25, replay=False)

    async def _market_move_input(self, label, callback):
        try:
            async with asyncio.timeout(10):
                return await callback()
        except Exception as exc:
            logger.info("Market-move %s unavailable (%s)", label, type(exc).__name__)
            return None

    async def _run_market_move_sample(self, session, slot):
        previous = self.calendar.previous_session(session.date)

        async def spy_close():
            if previous is None:
                return None
            rows = await self.prices.get_daily_bars(["SPY"], start_date=previous.date, end_date=previous.date)
            return next((row.close for row in rows.get("SPY", ()) if row.session_date == previous.date), None)

        async def vix():
            if self.market_move_vix is None:
                return None
            # Inject only a real intraday cash VIX feed. Its verified close must
            # be for previous.date; FRED daily data and VIXY are not substitutes.
            return await self.market_move_vix(session, previous)

        close, vix_data, current_macro = await asyncio.gather(
            self._market_move_input("prior SPY close", spy_close),
            self._market_move_input("VIX", vix),
            self._market_move_input("macro", self.macro.check_conditions),
        )
        quotes = await self._market_move_input(
            "SPY", lambda: self.prices.get_quotes(["SPY"], purpose="brief", max_age_s=90),
        )
        now = _now_utc()
        if self._shutdown or not self._is_market_open(now) or not session.opens_at <= now < session.closes_at:
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "regular_session_unavailable"})
        readings, closes = {}, {"spy": close}
        quote = quotes.quotes.get("SPY") if quotes is not None else None
        if quote is not None and quote.is_market_hours:
            reading = market_move.valid_reading(quote.price, quote.as_of, now=now, opens_at=session.opens_at)
            if reading is not None:
                readings["spy"] = reading
        if isinstance(vix_data, tuple) and len(vix_data) == 2 and isinstance(vix_data[0], market_move.Reading):
            vix_reading, vix_close = vix_data
            reading = market_move.valid_reading(vix_reading.value, vix_reading.as_of, now=now,
                                                opens_at=session.opens_at)
            if reading is not None:
                readings["vix"] = reading
                if previous is not None:
                    closes["vix"] = vix_close

        regime = None
        if current_macro is not None and not current_macro.degraded:
            try:
                stamp = datetime.fromisoformat(current_macro.timestamp)
            except (ValueError, TypeError):
                stamp = None
            if (stamp is not None and stamp.utcoffset() is not None
                    and session.opens_at <= stamp <= now and now - stamp <= market_move.MAX_QUOTE_AGE):
                regime = current_macro.regime
        day = str(session.date)
        name, window = "market_move_rescan", f"{day}:{slot}"
        attempt = None
        with self.store.transaction():
            state = self.store.kv_get(MARKET_MOVE_STATE_KEY) or {}
            if state.get("session") != day:
                anchor = None
                if previous is not None and state.get("session") == str(previous.date):
                    prior_seconds = int((previous.closes_at - previous.opens_at).total_seconds())
                    prior_final_slot = (prior_seconds - 1) // MARKET_MOVE_SLOT_SECONDS
                    if state.get("slot") == prior_final_slot:
                        anchor = state.get("regime")
                state = {"regime_anchor": anchor}
            state, hits = market_move.observe(
                state, slot=slot, now=now, readings=readings, closes=closes, regime=regime,
                can_claim=name not in self._job_tasks and self.ledger.job_status(name, window) is None,
            )
            self.store.kv_set(MARKET_MOVE_STATE_KEY, {"session": day, **state})
            if hits:
                attempt = self.ledger.start_job(name, window).attempts
        if attempt is not None:
            # Claim and cap are atomic with the job row. Intentional at-most-once
            # semantics: an interrupted or failed rescan consumes its claim.
            self._job_tasks[name] = asyncio.create_task(
                self._run_scheduled_job(name, window, lambda: self._run_market_move_rescan(window, hits), 1500, attempt),
                name=f"stock-agent:{name}",
            )
        return JobOutcome(JobStatus.DONE, detail={"inputs": sorted(readings), "triggered": bool(hits)})

    async def _run_market_move_rescan(self, window, hits):
        if not self._is_market_open(_now_et()):
            return JobOutcome(JobStatus.SKIPPED, detail={"reason": "regular_session_unavailable", "triggers": hits})
        why = "; ".join(hit["text"] for hit in hits)
        await self._alert("info", "Market-move rescan",
                          f"{why}. Reviewing held positions and looking for new ideas. "
                          "The normal options scan will be requested; all research and risk limits still apply.",
                          key=f"market-move-rescan:{window}")
        result = await self.research.run("market_move", work_scope=f"market_move:{window}")
        request_options = getattr(self, "request_options_rescan", None)
        options_status = "not configured"
        if request_options is not None:
            try:
                options_status = request_options(window) or "requested"
            except Exception as exc:
                # Do not lose valid stock intents because the separate options
                # handoff was unavailable. This call only persists a request.
                options_status = "request unavailable"
                logger.warning("Market-move options request failed (%s)", type(exc).__name__)
        detail = {**result.detail, "triggers": hits, "options_rescan": options_status}
        if options_status == "outside_options_window":
            # The normal research run has already journalled its stock stages.
            # Append just this additional skip so it cannot duplicate stock counts.
            outside = {"outside_options_window": 1}
            self.journal.append("research.entry_funnel", job="market_move_options",
                                session_date=window.split(":", 1)[0], rejected_by_reason=outside)
            funnel = dict(detail.get("entry_funnel") or {})
            rejected = {**(funnel.get("rejected_by_reason") or {}), **outside}
            detail["entry_funnel"] = {**funnel, "rejected_by_reason": rejected}
        return JobOutcome(result.status, result.intents, detail, result.option_candidates)

    # ── Morning Brief ────────────────────────────────────────────────

    async def _send_morning_brief(self):
        """Honest morning brief posted to #announcements from reconciled state."""
        try:
            from stock_agent.reporting import ReportBuilder, _safe_report_reason

            now = _now_et()
            day_key = now.strftime("%Y-%m-%d")
            self._morning_brief_done_today = day_key
            snap = self.ledger.last_snapshot() if self.ledger is not None else None
            snap_stale = (
                snap is None
                or (now - snap.as_of.astimezone(ET)) > timedelta(minutes=15)
            )
            if snap_stale and self.ledger is not None and hasattr(self.ledger, "refresh"):
                try:
                    snap = await self.ledger.refresh("morning_brief")
                except Exception as exc:
                    logger.warning("Morning brief refresh fallback failed (%s)", type(exc).__name__)

            macro_embed: dict | None = None
            macro_svc = getattr(self, "macro", None)
            if macro_svc is not None:
                try:
                    macro_snap = macro_svc.get_last_snapshot()
                    if macro_snap is None:
                        macro_snap = await macro_svc.check_conditions()
                    if macro_snap is not None:
                        macro_embed = macro_svc.format_discord_brief(macro_snap)
                        macro_embed["title"] = "\U0001f30d Market Conditions"
                except Exception as exc:
                    logger.warning("Could not fetch macro data for morning brief (%s)", type(exc).__name__)

            builder = ReportBuilder(
                self.config,
                ledger=self.ledger,
                price_service=getattr(self, "prices", None),
                health_registry=getattr(self, "health", None),
                options_store=getattr(self, "options_store", None),
                options_ledger=getattr(self, "options_ledger", None),
                calendar=getattr(self, "calendar", None),
                research_store=getattr(self, "research_store", None),
                options_recovery_line=_options_recovery_line(self),
                clock=_now_utc,
            )

            entry_locks = None
            lock_fn = getattr(self, "get_entry_locks", None)
            if callable(lock_fn):
                try:
                    entry_locks = lock_fn()
                except Exception as exc:
                    logger.warning("Could not read scheduler entry locks (%s)", type(exc).__name__)

            brief_status = "skipped"
            try:
                embeds = await builder.build_morning_brief(
                    snapshot=snap,
                    as_of=now,
                    macro_embed=macro_embed,
                    entry_locks=entry_locks,
                )
                if self.alerts is not None:
                    enq = self.alerts.alert(
                        "info",
                        f"Morning Brief — {day_key}",
                        "",
                        key=f"morning_brief:{day_key}",
                        channel_key="announcements",
                        embeds=embeds,
                    )
                    brief_status = "enqueued" if enq else "suppressed"
                elif self.discord is not None:
                    ch = self.discord.channels.get("announcements", "")
                    if ch:
                        ok = await self.discord._send_multi_embed(ch, embeds)
                        brief_status = "delivered" if ok else "delivery_failed"
            except Exception as e:
                brief_status = f"degraded:{type(e).__name__}"
                reason = _safe_report_reason(e, self.config)
                logger.error("Morning brief failed (%s)", type(e).__name__)
                fallback_embeds = [
                    {
                        "title": f"☕ Morning Brief — {day_key}",
                        "description": f"report unavailable: {reason}",
                        "color": 0xEF4444,
                    }
                ]
                try:
                    if self.alerts is not None:
                        self.alerts.alert(
                            "warning",
                            f"Morning Brief — {day_key}",
                            f"report unavailable: {reason}",
                            key=f"morning_brief_unavailable:{day_key}",
                            channel_key="announcements",
                            embeds=fallback_embeds,
                        )
                    elif self.discord is not None:
                        ch = self.discord.channels.get("announcements", "")
                        if ch:
                            await self.discord._send_multi_embed(ch, fallback_embeds)
                except Exception as alert_err:
                    logger.warning("Morning brief fallback alert failed (%s)", type(alert_err).__name__)

            if self.alerts is not None:
                try:
                    sent = await self.alerts.flush()
                    logger.info(
                        "Morning brief outcome=%s (outbox flushed=%s)",
                        brief_status,
                        sent,
                    )
                except Exception as flush_err:
                    logger.warning("Morning brief outbox flush failed (%s)", type(flush_err).__name__)
            else:
                logger.info("Morning brief outcome=%s", brief_status)
        except Exception as outer_err:
            logger.error("Morning brief outer guard caught %s", type(outer_err).__name__)

    # ── Cleanup ──────────────────────────────────────────────────────

    async def _cleanup(self):
        """Cut off new work, drain order paths, then release network and database resources."""
        self.shutdown()
        notify_systemd("STOPPING=1\nSTATUS=Draining trading tasks")
        # PDT hook H1: the coverage read is never cancelled into a clock fault; it sees
        # _shutdown and stops before its next read, so it drains with the active work
        passive = [task for name, task in self._job_tasks.items() if name not in {"options", "pdt-coverage"}]
        if self._telemetry_task is not None:
            passive.append(self._telemetry_task)
        for task in passive:
            task.cancel()
        active = [task for task in (self._order_task, self._options_task, self._job_tasks.get("options"),
                                    self._job_tasks.get("pdt-coverage"))
                  if task is not None]
        if self.engine is not None:
            active.append(asyncio.create_task(self.engine.drain(EXECUTION_DRAIN_SECONDS)))
        all_tasks = set(passive + active)
        if all_tasks:
            done, pending = await asyncio.wait(all_tasks, timeout=SHUTDOWN_DRAIN_SECONDS)
            if pending:
                await self._alert("critical", "Shutdown drain deadline exceeded",
                                  "Unresolved broker intents will be recovered by client order ID on startup.",
                                  key="shutdown-drain")
                for task in pending:
                    task.cancel()
                finished, _ = await asyncio.wait(pending, timeout=2)
                done.update(finished)
            for task in done:
                if not task.cancelled():
                    task.exception()
        self._state_ready = False
        self._publish_runtime()
        await self._alert("info", "Stock agent stopped", "In-flight order recovery remains durable.")
        if self._pending_ledger_alerts:
            _, pending_alerts = await asyncio.wait(self._pending_ledger_alerts, timeout=2)
            for task in pending_alerts:
                task.cancel()

        seen = set()
        # lead N5 / N5b (4) (B10): the broker closes FIRST, so no session worker can hand over
        # an incident page after the drain's final save; then the drain stops and saves
        broker = getattr(self, "broker", None)
        if broker is not None:
            seen.add(id(broker))
            close = getattr(broker, "aclose", None) or getattr(broker, "close", None)
            if close is not None:
                try:
                    async with asyncio.timeout(1):
                        await close()
                except Exception:
                    logger.warning("Service resource did not close: %s", "broker")
                except BaseException:
                    # test K (B11): a cancellation during the broker close never skips the
                    # incident stop / seal; it propagates after it
                    await self._cleanup_incident_delivery()
                    raise
        await self._cleanup_incident_delivery()
        dynamic = (
            "telegram", "discord", "macro", "alerts", "prices", "news", "llm", "broker",
            "_desk_provider", "http", "heartbeat",
        )
        for name in dynamic:
            resource = getattr(self, name, None)
            if resource is None or id(resource) in seen:
                continue
            seen.add(id(resource))
            close = getattr(resource, "aclose", None) or getattr(resource, "close", None)
            if close is not None:
                try:
                    async with asyncio.timeout(1):
                        await close()
                except Exception:
                    logger.warning("Service resource did not close: %s", name)
        self.store.close()
        logger.info("Cleanup complete")
