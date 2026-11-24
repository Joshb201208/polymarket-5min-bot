"""Provider and input health registry (Decision A12).

Tracks per-provider/endpoint health, consecutive failures, HTTP 402/403 plan-block
suppression (persisted across restarts via StateStore.kv so blocked endpoints are
not retried every loop), per-symbol quote/news freshness, and ResearchGate's
`research_entry_blockers(symbol, now)` contract.

Supports `defer_load=True` and lazy `load_state()` so constructing the singleton
before `StateStore.open()` never reads SQLite prematurely.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from stock_agent.config import Config
from stock_agent.http_safety import scrub_secrets
from stock_agent.research_schemas import utc_datetime
from stock_agent.state_store import StateStore, StateUnavailable

logger = logging.getLogger(__name__)

_HTTP_STATUS_RE = re.compile(r"\b(401|402|403|404|422|429|5\d\d)\b")
_KV_HEALTH_KEY = "health:provider_registry:v1"

DEFAULT_PLAN_BLOCK_TTL = timedelta(hours=24)
DEFAULT_QUOTE_MAX_AGE_S = 300.0
DEFAULT_NEWS_MAX_AGE_S = 900.0
UNHEALTHY_FAILURE_THRESHOLD = 3


class HealthState(StrEnum):
    HEALTHY = "healthy"
    OK = "ok"
    DEGRADED = "degraded"
    STALE = "stale"
    UNHEALTHY = "unhealthy"
    DEAD = "dead"
    ABSENT = "absent"
    PLAN_BLOCKED = "plan_blocked"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class InputHealthStatus:
    provider: str
    capability: str
    state: HealthState
    required_for_trading: bool
    last_ok_at: datetime | None = None
    last_error_at: datetime | None = None
    consecutive_failures: int = 0
    last_status_code: int | None = None
    last_error_summary: str | None = None
    blocked_until: datetime | None = None
    row_count: int | None = None
    age_days: float | None = None
    quote_grade: str | None = None
    tier: str | None = None
    quote_age_sec: float | None = None
    quota_used: int | None = None
    quota_limit: int | None = None
    detected_tier: str | None = None
    latched_reason: str | None = None

    def __post_init__(self) -> None:
        if self.tier is None and self.detected_tier is not None:
            object.__setattr__(self, "tier", self.detected_tier)
        elif self.detected_tier is None and self.tier is not None:
            object.__setattr__(self, "detected_tier", self.tier)

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.capability}"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider": self.provider,
            "capability": self.capability,
            "state": self.state.value,
            "required_for_trading": self.required_for_trading,
            "last_ok_at": self.last_ok_at.isoformat() if self.last_ok_at else None,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
            "consecutive_failures": self.consecutive_failures,
            "last_status_code": self.last_status_code,
            "last_error_summary": self.last_error_summary,
            "blocked_until": self.blocked_until.isoformat() if self.blocked_until else None,
        }
        if self.row_count is not None:
            payload["row_count"] = self.row_count
        if self.age_days is not None:
            payload["age_days"] = round(float(self.age_days), 3)
        if self.quote_grade is not None:
            payload["quote_grade"] = self.quote_grade
        if self.tier is not None:
            payload["tier"] = self.tier
            payload["detected_tier"] = self.tier
        if self.quote_age_sec is not None:
            payload["quote_age_sec"] = round(float(self.quote_age_sec), 2)
        if self.quota_used is not None:
            payload["quota_used"] = int(self.quota_used)
        if self.quota_limit is not None:
            payload["quota_limit"] = int(self.quota_limit)
        if self.latched_reason is not None:
            payload["latched_reason"] = self.latched_reason
        return payload


@dataclass(frozen=True)
class SymbolFreshness:
    symbol: str
    as_of: datetime
    source: str
    fresh: bool = True


TransitionCallback = Callable[[InputHealthStatus, HealthState], Any]

_REQUIRED_CAPABILITIES: set[tuple[str, str]] = {
    ("prices", "quotes"),
    ("news", "poll"),
    ("llm", "research"),
}


def _parse_iso(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return utc_datetime(raw)
    except ValueError:
        return None


class ProviderHealthRegistry:
    """Central input-health registry queried by ResearchGate, services, and briefs."""

    def __init__(
        self,
        config: Any = Config,
        *,
        store: StateStore | None = None,
        defer_load: bool = False,
        now: Callable[[], datetime] | None = None,
        plan_block_ttl: timedelta = DEFAULT_PLAN_BLOCK_TTL,
        quote_max_age_s: float = DEFAULT_QUOTE_MAX_AGE_S,
        news_max_age_s: float = DEFAULT_NEWS_MAX_AGE_S,
        on_transition: TransitionCallback | None = None,
        llm_route_healthy: Callable[[datetime], bool] | None = None,
        active_broker: str = "alpaca",
        broker_configured: bool | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self._active_broker = active_broker
        self._broker_configured = broker_configured
        self._now = now or (lambda: datetime.now(UTC))
        self.plan_block_ttl = plan_block_ttl
        self.quote_max_age_s = float(quote_max_age_s)
        self.news_max_age_s = float(news_max_age_s)
        self._listeners: list[TransitionCallback] = []
        if on_transition is not None:
            self._listeners.append(on_transition)
        self._llm_route_healthy = llm_route_healthy

        self._statuses: dict[tuple[str, str], InputHealthStatus] = {}
        self._symbol_blocks: dict[tuple[str, str, str], datetime] = {}
        self._quotes: dict[str, SymbolFreshness] = {}
        self._news: dict[str, SymbolFreshness] = {}
        self._missing_key_alerted: set[str] = set()
        self._state_loaded: bool = store is None

        self._seed_defaults()
        if not defer_load:
            self.load_state()

    def register_listener(self, callback: TransitionCallback) -> None:
        """Register a state-transition listener for alerts_reporting."""
        self._listeners.append(callback)

    def _seed_defaults(self) -> None:
        alpaca_configured = bool(
            getattr(self.config, "ALPACA_API_KEY", "") and getattr(self.config, "ALPACA_SECRET_KEY", "")
        )
        native_configured = self._broker_configured is True
        finnhub_configured = bool(getattr(self.config, "FINNHUB_API_KEY", ""))
        fmp_configured = bool(getattr(self.config, "FMP_API_KEY", ""))
        tipranks_enabled = bool(getattr(self.config, "TIPRANKS_ENABLED", True))
        orats_flag = bool(getattr(self.config, "ORATS_ENABLED", False))
        uw_flag = bool(getattr(self.config, "UNUSUAL_WHALES_ENABLED", False))
        proxy = bool(getattr(self.config, "STOCK_AGENT_CREDENTIAL_PROXY", False))
        orats_has_key = proxy or bool(
            (getattr(self.config, "ORATS_API_TOKEN", "") or "").strip()
            or (getattr(self.config, "ORATS_API_KEY", "") or "").strip()
        )
        uw_has_key = proxy or bool(
            (getattr(self.config, "UNUSUAL_WHALES_API_KEY", "") or "").strip()
            or (getattr(self.config, "UW_API_TOKEN", "") or "").strip()
        )
        llm_configured = any(
            bool(getattr(self.config, attr, ""))
            for attr in ("PERPLEXITY_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
        )

        defaults: list[tuple[str, str, bool, bool]] = [
            (self._active_broker, "broker", True,
             alpaca_configured if self._broker_configured is None else self._broker_configured),
            ("alpaca", "quotes", not native_configured, alpaca_configured),
            ("alpaca", "bars", False, alpaca_configured),
            ("alpaca", "news", not native_configured, alpaca_configured),
            ("prices", "quotes", True, native_configured or alpaca_configured or finnhub_configured or fmp_configured),
            ("news", "poll", True, alpaca_configured or finnhub_configured),
            ("llm", "research", True, llm_configured),
            ("finnhub", "company_news", False, finnhub_configured),
            ("finnhub", "earnings_calendar", False, finnhub_configured),
            ("finnhub", "fundamentals", False, finnhub_configured),
            ("fmp", "quotes", False, fmp_configured),
            ("fmp", "fundamentals", False, fmp_configured),
            ("fmp", "screener", False, fmp_configured),
            ("sec", "edgar", False, True),
            ("tipranks", "screener", False, tipranks_enabled),
        ]
        for provider, capability, required, enabled in defaults:
            if (provider, capability) == ("tipranks", "screener"):
                state = HealthState.ABSENT if enabled else HealthState.DISABLED
            else:
                state = HealthState.UNKNOWN if enabled else HealthState.DISABLED
            self._statuses[(provider, capability)] = InputHealthStatus(
                provider=provider,
                capability=capability,
                state=state,
                required_for_trading=required,
            )

        from stock_agent.options_reporting import options_v2_enabled

        if options_v2_enabled(self.config) or orats_flag or uw_flag or orats_has_key or uw_has_key:
            self.seed_options_desk_rows()

    def _provider_enabled_without_key(self, provider: str) -> bool:
        proxy = bool(getattr(self.config, "STOCK_AGENT_CREDENTIAL_PROXY", False))
        if proxy:
            return False
        if provider == "orats":
            flag = bool(getattr(self.config, "ORATS_ENABLED", False))
            has_key = bool(
                (getattr(self.config, "ORATS_API_TOKEN", "") or "").strip()
                or (getattr(self.config, "ORATS_API_KEY", "") or "").strip()
            )
            return flag and not has_key
        if provider == "unusual_whales":
            flag = bool(getattr(self.config, "UNUSUAL_WHALES_ENABLED", False))
            has_key = bool(
                (getattr(self.config, "UNUSUAL_WHALES_API_KEY", "") or "").strip()
                or (getattr(self.config, "UW_API_TOKEN", "") or "").strip()
            )
            return flag and not has_key
        return False

    def _emit_missing_key_once(self, status: InputHealthStatus, *, alerts: Any = None) -> None:
        provider = status.provider
        if provider in self._missing_key_alerted:
            return
        self._missing_key_alerted.add(provider)
        logger.warning(
            "Options provider %s enabled without API credential; latched missing_key until restart "
            "(equity trading and option exits unaffected).",
            provider,
        )
        self._emit_if_changed(HealthState.UNKNOWN, status)
        if alerts is not None:
            handler = getattr(alerts, "handle_health_transition", None)
            if callable(handler) and handler not in self._listeners:
                try:
                    handler(status, HealthState.UNKNOWN)
                except Exception:
                    logger.debug("Optional missing_key alert sink failed", exc_info=True)

    def seed_options_desk_rows(self) -> None:
        """Seed ORATS, Unusual Whales, and Quote-Grade health rows with required_for_trading=False (R7)."""
        alpaca_configured = bool(
            getattr(self.config, "ALPACA_API_KEY", "") and getattr(self.config, "ALPACA_SECRET_KEY", "")
        )
        orats_configured = bool(
            getattr(self.config, "ORATS_ENABLED", False)
            or getattr(self.config, "ORATS_API_TOKEN", "")
            or getattr(self.config, "ORATS_API_KEY", "")
        )
        uw_configured = bool(
            getattr(self.config, "UNUSUAL_WHALES_ENABLED", False)
            or getattr(self.config, "UW_API_TOKEN", "")
            or getattr(self.config, "UNUSUAL_WHALES_API_KEY", "")
        )
        opt_defaults: tuple[tuple[str, str, bool], ...] = (
            ("alpaca", "options_quotes", alpaca_configured),
            ("orats", "tier", orats_configured),
            ("orats", "quotes_greeks", orats_configured),
            ("orats", "vol_surface", orats_configured),
            ("orats", "eod_history", orats_configured),
            ("orats", "options_data", orats_configured),
            ("unusual_whales", "flow", uw_configured),
            ("unusual_whales", "market_positioning", uw_configured),
            ("unusual_whales", "darkpool", uw_configured),
        )
        for provider, capability, enabled in opt_defaults:
            if (provider, capability) in self._statuses:
                continue
            self._statuses[(provider, capability)] = InputHealthStatus(
                provider=provider,
                capability=capability,
                state=HealthState.UNKNOWN if enabled else HealthState.DISABLED,
                required_for_trading=False,
                quote_grade="indicative" if (provider, capability) == ("alpaca", "options_quotes") else None,
            )

    def load_state(self) -> bool:
        """Hydrate persisted plan-blocks and statuses from StateStore once open."""
        if self.store is None:
            self._state_loaded = True
            return True
        try:
            raw = self.store.kv_get(_KV_HEALTH_KEY)
        except StateUnavailable:
            return False
        self._state_loaded = True
        if not isinstance(raw, dict):
            return True
        now = utc_datetime(self._now())
        for item in raw.get("statuses", ()):
            if not isinstance(item, dict):
                continue
            provider = str(item.get("provider", "")).strip()
            capability = str(item.get("capability", "")).strip()
            if not provider or not capability:
                continue
            if capability == "broker" and provider != self._active_broker:
                continue  # Never reuse health from another broker's epoch.
            blocked_until = _parse_iso(item.get("blocked_until"))
            state_raw = str(item.get("state", HealthState.UNKNOWN.value))
            try:
                state = HealthState(state_raw)
            except ValueError:
                state = HealthState.UNKNOWN
            if state is HealthState.PLAN_BLOCKED and (blocked_until is None or blocked_until <= now):
                state = HealthState.UNKNOWN
                blocked_until = None
            existing = self._statuses.get((provider, capability))
            required = bool(
                item.get(
                    "required_for_trading",
                    existing.required_for_trading
                    if existing
                    else self._required_by_default(provider, capability),
                )
            )
            if existing and existing.state is HealthState.DISABLED:
                continue
            if existing and (existing.last_ok_at is not None or existing.last_error_at is not None):
                continue
            self._statuses[(provider, capability)] = InputHealthStatus(
                provider=provider,
                capability=capability,
                state=state,
                required_for_trading=required,
                last_ok_at=_parse_iso(item.get("last_ok_at")),
                last_error_at=_parse_iso(item.get("last_error_at")),
                consecutive_failures=int(item.get("consecutive_failures", 0) or 0),
                last_status_code=item.get("last_status_code"),
                last_error_summary=item.get("last_error_summary"),
                blocked_until=blocked_until,
                row_count=int(item["row_count"]) if item.get("row_count") is not None else None,
                age_days=float(item["age_days"]) if item.get("age_days") is not None else None,
                quote_grade=str(item["quote_grade"]) if item.get("quote_grade") is not None else None,
                tier=str(item["tier"]) if item.get("tier") is not None else (
                    str(item["detected_tier"]) if item.get("detected_tier") else None
                ),
                quote_age_sec=float(item["quote_age_sec"]) if item.get("quote_age_sec") is not None else None,
                quota_used=int(item["quota_used"]) if item.get("quota_used") is not None else None,
                quota_limit=int(item["quota_limit"]) if item.get("quota_limit") is not None else None,
                latched_reason=str(item["latched_reason"]) if item.get("latched_reason") else None,
            )

        sym_blocks = raw.get("symbol_blocks", {})
        if isinstance(sym_blocks, dict):
            for composite, until_raw in sym_blocks.items():
                parts = str(composite).split(":", 2)
                until = _parse_iso(until_raw)
                if len(parts) == 3 and until is not None and until > now:
                    self._symbol_blocks.setdefault((parts[0], parts[1], parts[2]), until)
        return True

    _load_persisted = load_state

    def _ensure_loaded(self) -> None:
        if not self._state_loaded:
            self.load_state()

    def _expire_if_due(self, key: tuple[str, str], now_utc: datetime) -> InputHealthStatus | None:
        st = self._statuses.get(key)
        if st is None:
            return None
        if st.state is HealthState.PLAN_BLOCKED and st.blocked_until is not None and st.blocked_until <= now_utc:
            restored = HealthState.HEALTHY if st.last_ok_at is not None else HealthState.UNKNOWN
            updated = InputHealthStatus(
                provider=st.provider,
                capability=st.capability,
                state=restored,
                required_for_trading=st.required_for_trading,
                last_ok_at=st.last_ok_at,
                last_error_at=st.last_error_at,
                consecutive_failures=0,
                last_status_code=st.last_status_code,
                last_error_summary=st.last_error_summary,
                blocked_until=None,
            )
            self._statuses[key] = updated
            return updated
        return st

    def _persist(self) -> None:
        if self.store is None:
            return
        self._ensure_loaded()
        now = utc_datetime(self._now())
        active_symbol_blocks = {
            f"{p}:{c}:{s}": until.isoformat()
            for (p, c, s), until in list(self._symbol_blocks.items())
            if until > now
        }
        if len(active_symbol_blocks) > 500:
            sorted_items = sorted(active_symbol_blocks.items(), key=lambda kv: kv[1], reverse=True)[:500]
            active_symbol_blocks = dict(sorted_items)
        payload = {
            "statuses": [st.to_dict() for st in self._statuses.values()],
            "symbol_blocks": active_symbol_blocks,
        }
        try:
            self.store.kv_set(_KV_HEALTH_KEY, payload)
        except StateUnavailable:
            return
        except Exception as exc:
            logger.warning("Failed to persist provider health registry: %s", scrub_secrets(str(exc)))

    def _emit_if_changed(self, previous: HealthState, updated: InputHealthStatus) -> None:
        if previous == updated.state:
            return
        for cb in tuple(self._listeners):
            try:
                cb(updated, previous)
            except Exception as exc:
                logger.warning("Health transition callback error: %s", scrub_secrets(str(exc)))

    def is_required(self, provider: str, capability: str) -> bool:
        existing = self._statuses.get((provider, capability))
        if existing is not None:
            return existing.required_for_trading
        return self._required_by_default(provider, capability)

    def _required_by_default(self, provider: str, capability: str) -> bool:
        return (provider, capability) == (self._active_broker, "broker") or (
            provider, capability
        ) in _REQUIRED_CAPABILITIES

    def is_blocked(
        self,
        provider: str,
        capability: str,
        symbol: str | None = None,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return True when endpoint or specific symbol is plan-blocked (402/403) or disabled."""
        self._ensure_loaded()
        at = utc_datetime(now or self._now())
        st = self._expire_if_due((provider, capability), at)
        if st is not None:
            if st.state is HealthState.DISABLED:
                return True
            if st.latched_reason in ("missing_key", "rejected_key"):
                return True
            if st.state is HealthState.PLAN_BLOCKED:
                if st.blocked_until is None or st.blocked_until > at:
                    return True
        if symbol:
            sym = symbol.strip().upper()
            until = self._symbol_blocks.get((provider, capability, sym))
            if until is not None:
                if until > at:
                    return True
                self._symbol_blocks.pop((provider, capability, sym), None)
        return False

    def record_ok(
        self,
        provider: str,
        capability: str,
        *,
        required: bool | None = None,
        at: datetime | None = None,
        quote_grade: str | None = None,
        tier: str | None = None,
        quote_age_sec: float | None = None,
        quota_used: int | None = None,
        quota_limit: int | None = None,
    ) -> InputHealthStatus:
        """Record a successful provider/capability call."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        key = (provider, capability)
        prev = self._statuses.get(key)
        prev_state = prev.state if prev else HealthState.UNKNOWN
        req = prev.required_for_trading if (prev and required is None) else bool(
            required if required is not None else self._required_by_default(provider, capability)
        )
        updated = InputHealthStatus(
            provider=provider,
            capability=capability,
            state=HealthState.HEALTHY,
            required_for_trading=req,
            last_ok_at=ts,
            last_error_at=prev.last_error_at if prev else None,
            consecutive_failures=0,
            last_status_code=200,
            last_error_summary=None,
            blocked_until=None,
            quote_grade=quote_grade if quote_grade is not None else (prev.quote_grade if prev else None),
            tier=tier if tier is not None else (prev.tier if prev else None),
            quote_age_sec=quote_age_sec if quote_age_sec is not None else (prev.quote_age_sec if prev else None),
            quota_used=quota_used if quota_used is not None else (prev.quota_used if prev else None),
            quota_limit=quota_limit if quota_limit is not None else (prev.quota_limit if prev else None),
        )
        self._statuses[key] = updated
        if prev_state is HealthState.PLAN_BLOCKED or (prev and prev.consecutive_failures > 0):
            self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def record_options_health(
        self,
        provider: str,
        capability: str,
        state: HealthState | str = HealthState.HEALTHY,
        *,
        quote_grade: str | None = None,
        tier: str | None = None,
        quote_age_sec: float | None = None,
        quota_used: int | None = None,
        quota_limit: int | None = None,
        status_code: int | None = None,
        summary: str = "",
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Record ORATS, Unusual Whales, or Alpaca options quote-grade health (never blocks equity trading)."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        key = (provider, capability)
        prev = self._statuses.get(key)
        prev_state = prev.state if prev else HealthState.UNKNOWN
        resolved_state = state if isinstance(state, HealthState) else HealthState(str(state))
        if summary == "missing_key" or (
            resolved_state is HealthState.DISABLED and self._provider_enabled_without_key(provider)
        ):
            return self.latch_missing_key(provider, capability, at=at)
        if status_code == 401 and provider in ("orats", "unusual_whales"):
            return self.latch_rejected_key(provider, capability, status_code=401, summary=summary, at=at)
        if summary.startswith("unexpected_shape") and provider in ("orats", "unusual_whales"):
            return self.latch_unexpected_shape(provider, capability, summary=summary, at=at)
        if status_code in (402, 403):
            resolved_state = HealthState.PLAN_BLOCKED
        clean_summary = scrub_secrets(summary)[:240] if summary else None
        is_ok = resolved_state in (HealthState.HEALTHY, HealthState.OK)
        blocked_until = (ts + self.plan_block_ttl) if resolved_state is HealthState.PLAN_BLOCKED else None
        updated = InputHealthStatus(
            provider=provider,
            capability=capability,
            state=resolved_state,
            required_for_trading=False,
            last_ok_at=ts if is_ok else (prev.last_ok_at if prev else None),
            last_error_at=None if is_ok else ts,
            consecutive_failures=0 if is_ok else ((prev.consecutive_failures if prev else 0) + 1),
            last_status_code=status_code if status_code is not None else (200 if is_ok else None),
            last_error_summary=clean_summary,
            blocked_until=blocked_until,
            quote_grade=quote_grade if quote_grade is not None else (prev.quote_grade if prev else None),
            tier=tier if tier is not None else (prev.tier if prev else None),
            quote_age_sec=quote_age_sec,
            quota_used=quota_used if quota_used is not None else (prev.quota_used if prev else None),
            quota_limit=quota_limit if quota_limit is not None else (prev.quota_limit if prev else None),
        )
        self._statuses[key] = updated
        if prev_state != resolved_state or status_code in (401, 402, 403):
            self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def record_tipranks(
        self,
        state: HealthState | str,
        *,
        row_count: int = 0,
        age_days: float | None = None,
        summary: str = "",
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Record local TipRanks screener CSV status (ok / stale / dead / absent / disabled)."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        key = ("tipranks", "screener")
        prev = self._statuses.get(key)
        prev_state = prev.state if prev else HealthState.ABSENT
        resolved_state = state if isinstance(state, HealthState) else HealthState(str(state))
        clean_summary = scrub_secrets(summary)[:240] if summary else None
        is_usable = resolved_state in (HealthState.OK, HealthState.STALE)
        is_problem = resolved_state in (HealthState.STALE, HealthState.DEAD)
        updated = InputHealthStatus(
            provider="tipranks",
            capability="screener",
            state=resolved_state,
            required_for_trading=False,
            last_ok_at=ts if is_usable else (prev.last_ok_at if prev else None),
            last_error_at=ts if is_problem else (prev.last_error_at if prev else None),
            consecutive_failures=(prev.consecutive_failures + 1 if prev else 1) if is_problem else 0,
            last_status_code=None,
            last_error_summary=clean_summary,
            blocked_until=None,
            row_count=int(row_count),
            age_days=round(float(age_days), 3) if age_days is not None else None,
        )
        self._statuses[key] = updated
        if prev_state != resolved_state:
            self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def _quiet_set_orats_capability(
        self,
        capability: str,
        *,
        state: HealthState,
        ts: datetime,
        tier: str | None = None,
        quote_grade: str | None = None,
        summary: str | None = None,
        status_code: int | None = None,
        blocked_until: datetime | None = None,
        latched_reason: str | None = None,
    ) -> tuple[HealthState, InputHealthStatus]:
        key = ("orats", capability)
        prev = self._statuses.get(key)
        prev_state = prev.state if prev else HealthState.UNKNOWN
        is_ok = state in (HealthState.HEALTHY, HealthState.OK)
        updated = InputHealthStatus(
            provider="orats",
            capability=capability,
            state=state,
            required_for_trading=False,
            last_ok_at=ts if is_ok else (prev.last_ok_at if prev else None),
            last_error_at=None if is_ok or state is HealthState.DISABLED else ts,
            consecutive_failures=0 if is_ok or state is HealthState.DISABLED else ((prev.consecutive_failures if prev else 0) + 1),
            last_status_code=status_code if status_code is not None else (200 if is_ok else None),
            last_error_summary=summary,
            blocked_until=blocked_until,
            quote_grade=quote_grade if quote_grade is not None else (prev.quote_grade if prev else None),
            tier=tier if tier is not None else (prev.tier if prev else None),
            latched_reason=latched_reason,
        )
        self._statuses[key] = updated
        return prev_state, updated

    def record_orats_tier(
        self,
        tier: str,
        *,
        state: HealthState = HealthState.HEALTHY,
        summary: str = "",
        status_code: int | None = None,
        blocked_until: datetime | None = None,
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Record latched ORATS plan tier and converge subordinate ORATS rows with at most 1 transition."""
        self._ensure_loaded()
        if state is HealthState.DISABLED and self._provider_enabled_without_key("orats"):
            return self.latch_missing_key("orats", "tier", at=at)
        ts = utc_datetime(at or self._now())
        tier_str = str(tier).strip() or "unavailable"
        if tier_str == "unavailable" and state is not HealthState.DISABLED and status_code in (401, 402, 403):
            self.latch_rejected_key("orats", "options_data", status_code=status_code, summary=summary, at=ts)
            return self._statuses[("orats", "tier")]

        clean_summary = scrub_secrets(summary)[:240] if summary else None
        prev_tier_obj = self._statuses.get(("orats", "tier"))

        prev_tier_state, updated_tier = self._quiet_set_orats_capability(
            "tier",
            state=state,
            ts=ts,
            tier=tier_str,
            summary=None if state in (HealthState.HEALTHY, HealthState.OK) else clean_summary,
            status_code=status_code,
            blocked_until=blocked_until,
        )

        if state is HealthState.DISABLED:
            opt_prev, opt_updated = self._quiet_set_orats_capability(
                "options_data", state=HealthState.DISABLED, ts=ts, tier=tier_str, summary=clean_summary
            )
            self._quiet_set_orats_capability("quotes_greeks", state=HealthState.DISABLED, ts=ts, tier=tier_str, summary=clean_summary)
            self._quiet_set_orats_capability("vol_surface", state=HealthState.DISABLED, ts=ts, tier=tier_str, summary=clean_summary)
            self._quiet_set_orats_capability("eod_history", state=HealthState.DISABLED, ts=ts, tier=tier_str, summary=clean_summary)
        elif tier_str == "live_opra":
            opt_prev, opt_updated = self._quiet_set_orats_capability(
                "options_data", state=HealthState.HEALTHY, ts=ts, tier=tier_str, quote_grade="realtime"
            )
            self._quiet_set_orats_capability("quotes_greeks", state=HealthState.HEALTHY, ts=ts, tier=tier_str, quote_grade="realtime")
            self._quiet_set_orats_capability("vol_surface", state=HealthState.HEALTHY, ts=ts, tier=tier_str)
        elif tier_str == "live_derived":
            opt_prev, opt_updated = self._quiet_set_orats_capability(
                "options_data", state=HealthState.HEALTHY, ts=ts, tier=tier_str
            )
            self._quiet_set_orats_capability(
                "quotes_greeks",
                state=HealthState.DEGRADED,
                ts=ts,
                tier=tier_str,
                summary="live_derived: greeks live, OPRA bid/ask null",
            )
            self._quiet_set_orats_capability("vol_surface", state=HealthState.HEALTHY, ts=ts, tier=tier_str)
        elif tier_str == "delayed":
            opt_prev, opt_updated = self._quiet_set_orats_capability(
                "options_data", state=HealthState.HEALTHY, ts=ts, tier=tier_str, quote_grade="delayed"
            )
            self._quiet_set_orats_capability("quotes_greeks", state=HealthState.HEALTHY, ts=ts, tier=tier_str, quote_grade="delayed")
            self._quiet_set_orats_capability("vol_surface", state=HealthState.HEALTHY, ts=ts, tier=tier_str)
        else:
            opt_prev, opt_updated = self._quiet_set_orats_capability(
                "options_data",
                state=state,
                ts=ts,
                tier=tier_str,
                summary=clean_summary,
                status_code=status_code,
                blocked_until=blocked_until,
            )
            self._quiet_set_orats_capability(
                "quotes_greeks",
                state=state,
                ts=ts,
                tier=tier_str,
                summary=clean_summary,
                status_code=status_code,
                blocked_until=blocked_until,
            )
            self._quiet_set_orats_capability(
                "vol_surface",
                state=state,
                ts=ts,
                tier=tier_str,
                summary=clean_summary,
                status_code=status_code,
                blocked_until=blocked_until,
            )

        if (
            prev_tier_state != state
            or opt_prev != opt_updated.state
            or (prev_tier_obj and prev_tier_obj.tier != tier_str)
        ):
            self._persist()
        if opt_prev != opt_updated.state:
            self._emit_if_changed(opt_prev, opt_updated)
        elif prev_tier_state != updated_tier.state:
            self._emit_if_changed(prev_tier_state, updated_tier)
        return updated_tier

    def record_failure(
        self,
        provider: str,
        capability: str,
        *,
        status_code: int | None = None,
        summary: str = "",
        symbol: str | None = None,
        required: bool | None = None,
        force_unhealthy: bool = False,
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Record a failed call; HTTP 402/403 triggers plan-block suppression."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        key = (provider, capability)
        prev = self._statuses.get(key)
        prev_state = prev.state if prev else HealthState.UNKNOWN
        req = prev.required_for_trading if (prev and required is None) else bool(
            required if required is not None else self._required_by_default(provider, capability)
        )
        clean_summary = scrub_secrets(summary)[:240] if summary else (
            f"HTTP {status_code}" if status_code is not None else "provider error"
        )
        failures = (prev.consecutive_failures if prev else 0) + 1
        blocked_until: datetime | None = None

        if status_code in (402, 403):
            until = ts + self.plan_block_ttl
            if symbol:
                # Symbol-scoped 402/403 blocks ONLY that symbol so healthy unrelated symbols continue!
                sym = symbol.strip().upper()
                self._symbol_blocks[(provider, capability, sym)] = until
                new_state = HealthState.DEGRADED
                blocked_until = None
            else:
                new_state = HealthState.PLAN_BLOCKED
                blocked_until = until
        elif status_code == 401 or force_unhealthy:
            new_state = HealthState.UNHEALTHY
        else:
            new_state = (
                HealthState.UNHEALTHY
                if failures >= UNHEALTHY_FAILURE_THRESHOLD
                else HealthState.DEGRADED
            )

        updated = InputHealthStatus(
            provider=provider,
            capability=capability,
            state=new_state,
            required_for_trading=req,
            last_ok_at=prev.last_ok_at if prev else None,
            last_error_at=ts,
            consecutive_failures=failures,
            last_status_code=status_code,
            last_error_summary=clean_summary,
            blocked_until=blocked_until,
        )
        self._statuses[key] = updated
        if status_code in (401, 402, 403) or new_state != prev_state:
            self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def report(
        self,
        provider: str,
        capability: str,
        ok: bool,
        error: str | None = None,
        *,
        status_code: int | None = None,
        symbol: str | None = None,
        at: datetime | None = None,
    ) -> None:
        """`HealthReport` callback compatible with PriceService and AssetRegistry."""
        if ok:
            self.record_ok(provider, capability, at=at)
            return
        inferred_code = status_code
        if inferred_code is None and error:
            match = _HTTP_STATUS_RE.search(error)
            if match:
                inferred_code = int(match.group(1))
        self.record_failure(
            provider,
            capability,
            status_code=inferred_code,
            summary=error or "",
            symbol=symbol,
            at=at,
        )

    # ------------------------------------------------- Domain convenience hooks

    def record_quote(
        self,
        symbol: str,
        as_of: datetime,
        *,
        source: str,
        fresh: bool = True,
        now: datetime | None = None,
    ) -> None:
        sym = symbol.strip().upper()
        quote_ts = utc_datetime(as_of)
        observed = utc_datetime(now or self._now())
        self._quotes[sym] = SymbolFreshness(symbol=sym, as_of=quote_ts, source=source, fresh=fresh)
        if fresh:
            self.record_ok("prices", "quotes", required=True, at=observed)

    def record_news_poll(
        self,
        symbols: Iterable[str],
        as_of: datetime,
        *,
        source: str,
        ok: bool = True,
        degraded: bool = False,
        include_market: bool = False,
        uncovered_symbols: Iterable[str] = (),
    ) -> None:
        poll_ts = utc_datetime(as_of)
        sym_list = [str(raw).strip().upper() for raw in symbols if raw and str(raw).strip()]
        for raw in uncovered_symbols:
            if raw:
                self._news.pop(str(raw).strip().upper(), None)
        if not ok:
            for sym in sym_list:
                self._news.pop(sym, None)
            self.record_failure(
                "news",
                "poll",
                summary="all news providers failed",
                required=True,
                force_unhealthy=True,
                at=poll_ts,
            )
            return

        if degraded:
            prev = self._statuses.get(("news", "poll"))
            prev_state = prev.state if prev else HealthState.UNKNOWN
            updated = InputHealthStatus(
                provider="news",
                capability="poll",
                state=HealthState.DEGRADED,
                required_for_trading=True,
                last_ok_at=poll_ts,
                last_error_at=prev.last_error_at if prev else None,
                consecutive_failures=0,
                last_status_code=200,
                last_error_summary="primary news degraded; secondary succeeded",
            )
            self._statuses[("news", "poll")] = updated
            self._emit_if_changed(prev_state, updated)
        else:
            self.record_ok("news", "poll", required=True, at=poll_ts)

        for sym in sym_list:
            self._news[sym] = SymbolFreshness(symbol=sym, as_of=poll_ts, source=source, fresh=True)

    def record_broker_ok(self, *, at: datetime | None = None) -> InputHealthStatus:
        return self.record_ok(self._active_broker, "broker", required=True, at=at)

    def record_broker_failure(
        self,
        *,
        summary: str = "broker check failed",
        status_code: int | None = None,
        at: datetime | None = None,
    ) -> InputHealthStatus:
        return self.record_failure(
            self._active_broker,
            "broker",
            status_code=status_code,
            summary=summary,
            required=True,
            force_unhealthy=True,
            at=at,
        )

    def record_llm_ok(self, provider: str, *, at: datetime | None = None) -> InputHealthStatus:
        self.record_ok(f"llm_{provider}", "route", required=False, at=at)
        return self.record_ok("llm", "research", required=True, at=at)

    def record_llm_failure(
        self,
        provider: str,
        *,
        summary: str = "",
        status_code: int | None = None,
        at: datetime | None = None,
    ) -> InputHealthStatus:
        return self.record_failure(
            f"llm_{provider}",
            "route",
            status_code=status_code,
            summary=summary,
            required=False,
            at=at,
        )

    # ------------------------------------------------- Options provider key latches (Slice I)

    _OPTIONS_DEFAULT_CAPABILITY: dict[str, str] = {
        "orats": "options_data",
        "unusual_whales": "flow",
    }

    def latch_missing_key(
        self,
        provider: str,
        capability: str | None = None,
        *,
        alerts: Any = None,
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Latch a missing vendor credential so options signals degrade cleanly without retry spam."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        cap = capability or self._OPTIONS_DEFAULT_CAPABILITY.get(provider, "options_data")
        key = (provider, cap)
        prev = self._statuses.get(key)
        if prev is not None and prev.latched_reason == "missing_key":
            return prev
        prev_state = prev.state if prev else HealthState.UNKNOWN
        summary_msg = f"{provider} credential not configured; options signal disabled until restart"
        updated = InputHealthStatus(
            provider=provider,
            capability=cap,
            state=HealthState.ABSENT,
            required_for_trading=False,
            last_ok_at=prev.last_ok_at if prev else None,
            last_error_at=ts,
            consecutive_failures=(prev.consecutive_failures if prev else 0) + 1,
            last_status_code=None,
            last_error_summary=summary_msg,
            blocked_until=None,
            tier="unavailable" if provider == "orats" else (prev.tier if prev else None),
            latched_reason="missing_key",
        )
        self._statuses[key] = updated
        if provider == "orats":
            for sub_cap in ("tier", "quotes_greeks", "vol_surface", "eod_history", "options_data"):
                if sub_cap == cap:
                    continue
                self._quiet_set_orats_capability(
                    sub_cap,
                    state=HealthState.ABSENT,
                    ts=ts,
                    tier="unavailable",
                    summary=summary_msg,
                    latched_reason="missing_key",
                )
        elif provider == "unusual_whales":
            for sub_cap in ("flow", "market_positioning", "darkpool"):
                if sub_cap == cap:
                    continue
                sub_prev = self._statuses.get(("unusual_whales", sub_cap))
                self._statuses[("unusual_whales", sub_cap)] = InputHealthStatus(
                    provider="unusual_whales",
                    capability=sub_cap,
                    state=HealthState.ABSENT,
                    required_for_trading=False,
                    last_ok_at=sub_prev.last_ok_at if sub_prev else None,
                    last_error_at=ts,
                    consecutive_failures=(sub_prev.consecutive_failures if sub_prev else 0) + 1,
                    last_status_code=None,
                    last_error_summary=summary_msg,
                    blocked_until=None,
                    tier=sub_prev.tier if sub_prev else None,
                    latched_reason="missing_key",
                )
        self._persist()
        self._emit_if_changed(prev_state, updated)
        if alerts is not None:
            handler = getattr(alerts, "handle_health_transition", None)
            if callable(handler) and handler not in self._listeners:
                try:
                    handler(updated, prev_state)
                except Exception:
                    logger.debug("Optional missing_key alert sink failed", exc_info=True)
        return updated

    def latch_rejected_key(
        self,
        provider: str,
        capability: str | None = None,
        *,
        status_code: int = 401,
        summary: str = "",
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Latch HTTP 401/403 rejected vendor credential for the session without blocking equity or exits."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        cap = capability or self._OPTIONS_DEFAULT_CAPABILITY.get(provider, "options_data")
        key = (provider, cap)
        prev = self._statuses.get(key)
        if prev is not None and prev.latched_reason == "rejected_key":
            return prev
        prev_state = prev.state if prev else HealthState.UNKNOWN
        clean_summary = (
            scrub_secrets(summary)[:240]
            if summary
            else f"{provider} credential rejected (HTTP {status_code}); latched until restart"
        )
        new_state = HealthState.PLAN_BLOCKED
        blocked_until = ts + self.plan_block_ttl
        updated = InputHealthStatus(
            provider=provider,
            capability=cap,
            state=new_state,
            required_for_trading=False,
            last_ok_at=prev.last_ok_at if prev else None,
            last_error_at=ts,
            consecutive_failures=(prev.consecutive_failures if prev else 0) + 1,
            last_status_code=status_code,
            last_error_summary=clean_summary,
            blocked_until=blocked_until,
            tier="unavailable" if provider == "orats" else (prev.tier if prev else None),
            latched_reason="rejected_key",
        )
        self._statuses[key] = updated
        if provider == "orats":
            sub_state = HealthState.PLAN_BLOCKED if status_code in (402, 403) else HealthState.UNHEALTHY
            sub_blocked = blocked_until if sub_state is HealthState.PLAN_BLOCKED else None
            for sub_cap in ("tier", "quotes_greeks", "vol_surface", "options_data"):
                if sub_cap == cap:
                    continue
                self._quiet_set_orats_capability(
                    sub_cap,
                    state=sub_state,
                    ts=ts,
                    tier="unavailable",
                    summary=clean_summary,
                    status_code=status_code,
                    blocked_until=sub_blocked,
                    latched_reason="rejected_key",
                )
        self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def latch_unexpected_shape(
        self,
        provider: str,
        capability: str | None = None,
        *,
        summary: str = "",
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Fail closed per provider when live vendor payload fails shape validation."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        cap = capability or self._OPTIONS_DEFAULT_CAPABILITY.get(provider, "options_data")
        key = (provider, cap)
        prev = self._statuses.get(key)
        clean_summary = (
            scrub_secrets(summary)[:240]
            if summary
            else f"{provider} returned unexpected payload shape; latched until restart"
        )
        if (
            prev is not None
            and prev.latched_reason == "unexpected_shape"
            and prev.last_error_summary == clean_summary
        ):
            return prev
        prev_state = prev.state if prev else HealthState.UNKNOWN
        updated = InputHealthStatus(
            provider=provider,
            capability=cap,
            state=HealthState.UNHEALTHY,
            required_for_trading=False,
            last_ok_at=prev.last_ok_at if prev else None,
            last_error_at=ts,
            consecutive_failures=(prev.consecutive_failures if prev else 0) + 1,
            last_status_code=prev.last_status_code if prev else None,
            last_error_summary=clean_summary,
            blocked_until=ts + self.plan_block_ttl,
            tier=prev.tier if prev else None,
            latched_reason="unexpected_shape",
        )
        self._statuses[key] = updated
        self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def record_provider_tier(
        self,
        provider: str,
        tier: str,
        *,
        capability: str | None = None,
        at: datetime | None = None,
    ) -> InputHealthStatus:
        """Latch startup-detected vendor tier (e.g. delayed / live / starter_quota_inferred)."""
        self._ensure_loaded()
        ts = utc_datetime(at or self._now())
        cap = capability or self._OPTIONS_DEFAULT_CAPABILITY.get(provider, "options_data")
        key = (provider, cap)
        prev = self._statuses.get(key)
        prev_state = prev.state if prev else HealthState.UNKNOWN
        clean_tier = scrub_secrets(str(tier).strip())[:64]
        updated = InputHealthStatus(
            provider=provider,
            capability=cap,
            state=HealthState.HEALTHY,
            required_for_trading=False,
            last_ok_at=ts,
            last_error_at=prev.last_error_at if prev else None,
            consecutive_failures=0,
            last_status_code=200,
            last_error_summary=None,
            blocked_until=None,
            tier=clean_tier or None,
            latched_reason=None,
        )
        self._statuses[key] = updated
        if prev is None or prev.tier != updated.tier or prev_state != updated.state:
            self._persist()
        self._emit_if_changed(prev_state, updated)
        return updated

    def provider_tier(self, provider: str, capability: str | None = None) -> str | None:
        self._ensure_loaded()
        cap = capability or self._OPTIONS_DEFAULT_CAPABILITY.get(provider, "options_data")
        st = self._statuses.get((provider, cap))
        return st.tier if st else None

    def probe_options_provider_keys(
        self,
        *,
        alerts: Any = None,
        at: datetime | None = None,
    ) -> dict[str, InputHealthStatus]:
        """Inspect config for enabled options providers missing keys and latch once without network I/O."""
        self._ensure_loaded()
        proxy = bool(getattr(self.config, "STOCK_AGENT_CREDENTIAL_PROXY", False))
        results: dict[str, InputHealthStatus] = {}

        if bool(getattr(self.config, "ORATS_ENABLED", False)):
            token = (
                (getattr(self.config, "ORATS_API_TOKEN", "") or "").strip()
                or (getattr(self.config, "ORATS_API_KEY", "") or "").strip()
            )
            if not token and not proxy:
                results["orats"] = self.latch_missing_key("orats", "options_data", alerts=alerts, at=at)
            else:
                st = self.status("orats", "options_data")
                if st is not None:
                    results["orats"] = st

        if bool(getattr(self.config, "UNUSUAL_WHALES_ENABLED", False)):
            uw_key = (
                (getattr(self.config, "UNUSUAL_WHALES_API_KEY", "") or "").strip()
                or (getattr(self.config, "UW_API_TOKEN", "") or "").strip()
            )
            if not uw_key and not proxy:
                results["unusual_whales"] = self.latch_missing_key(
                    "unusual_whales", "flow", alerts=alerts, at=at
                )
            else:
                st = self.status("unusual_whales", "flow")
                if st is not None:
                    results["unusual_whales"] = st

        return results

    def is_options_signal_available(
        self,
        provider: str,
        capability: str | None = None,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return False when an options signal is disabled or latched missing/rejected/unhealthy."""
        self._ensure_loaded()
        at = utc_datetime(now or self._now())
        cap = capability or self._OPTIONS_DEFAULT_CAPABILITY.get(provider, "options_data")
        if self.is_blocked(provider, cap, now=at):
            return False
        st = self._expire_if_due((provider, cap), at)
        if st is None:
            return False
        return st.state not in (
            HealthState.DISABLED,
            HealthState.ABSENT,
            HealthState.PLAN_BLOCKED,
            HealthState.UNHEALTHY,
            HealthState.DEAD,
        )

    DIRECTIONAL_NO_VENDOR_FAMILIES: tuple[str, ...] = (
        "long_call",
        "long_put",
        "call_debit_spread",
        "put_debit_spread",
    )

    def filter_openable_families_by_health(
        self,
        families: Iterable[str],
        *,
        orats_required_families: Iterable[str] = (
            "put_credit_spread",
            "call_credit_spread",
            "iron_condor",
            "long_straddle",
            "long_strangle",
            "protective_put",
            "index_put_hedge",
        ),
        uw_required_families: Iterable[str] = (),
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """Drop openable families whose required vendor signal is unavailable; exits unaffected."""
        orats_ok = self.is_options_signal_available("orats", "options_data", now=now)
        uw_ok = self.is_options_signal_available("unusual_whales", "flow", now=now)
        need_orats = {str(f).strip().lower() for f in orats_required_families}
        need_uw = {str(f).strip().lower() for f in uw_required_families}
        kept: list[str] = []
        for raw_fam in families:
            fam = str(raw_fam).strip().lower()
            if fam in need_orats and not orats_ok:
                continue
            if fam in need_uw and not uw_ok:
                continue
            kept.append(fam)
        return tuple(kept)

    def describe_options_family_lanes(
        self,
        families: Iterable[str] | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, str]:
        """Describe day-one lane availability per Wave-1 family without blocking the 4 directional lanes."""
        from stock_agent.config import WAVE1_OPEN_FAMILIES

        target_families = WAVE1_OPEN_FAMILIES if families is None else families
        orats_ok = self.is_options_signal_available("orats", "options_data", now=now)
        orats_st = self.status("orats", "options_data") or self.status("orats", "quotes_greeks")
        orats_reason = getattr(orats_st, "latched_reason", None) if orats_st is not None else None
        directional = set(self.DIRECTIONAL_NO_VENDOR_FAMILIES)
        lanes: dict[str, str] = {}
        for raw_fam in target_families:
            fam = str(raw_fam).strip().lower()
            if fam in directional or orats_ok:
                lanes[fam] = "active"
            elif orats_reason == "rejected_key":
                lanes[fam] = "blocked: ORATS key rejected"
            elif orats_reason == "unexpected_shape":
                lanes[fam] = "blocked: ORATS unexpected shape"
            else:
                lanes[fam] = "waiting for ORATS key"
        return lanes

    def _has_healthy_llm_route(self, now_utc: datetime) -> bool:
        if self._llm_route_healthy is not None:
            return bool(self._llm_route_healthy(now_utc))
        overall = self._expire_if_due(("llm", "research"), now_utc)
        if overall and overall.state in (
            HealthState.UNHEALTHY,
            HealthState.DISABLED,
            HealthState.PLAN_BLOCKED,
        ):
            return False

        provider_key_attrs = (
            ("perplexity", "PERPLEXITY_API_KEY"),
            ("openai", "OPENAI_API_KEY"),
            ("anthropic", "ANTHROPIC_API_KEY"),
        )
        configured = [
            prov for prov, attr in provider_key_attrs if bool(getattr(self.config, attr, ""))
        ]
        if not configured:
            return bool(overall and overall.state is HealthState.HEALTHY)

        for prov in configured:
            st = self._expire_if_due((f"llm_{prov}", "route"), now_utc)
            if st is None:
                return True
            if st.state in (HealthState.HEALTHY, HealthState.UNKNOWN):
                return True
        return False

    # ------------------------------------------------- ResearchGate A12 contract

    def research_entry_blockers(
        self,
        symbol: str,
        now: datetime | None = None,
        *,
        quote_max_age_s: float | None = None,
        news_max_age_s: float | None = None,
    ) -> tuple[str, ...]:
        """Return A12 entry blockers for `symbol` at `now` (empty tuple = healthy).

        Required inputs for a NEW ENTRY (Decision A12):
        1. Verified healthy active broker
        2. Fresh positive quote for `symbol`
        3. Fresh healthy news poll explicitly covering `symbol`
        4. At least one healthy configured LLM route
        """
        self._ensure_loaded()
        now_utc = utc_datetime(now or self._now())
        sym = symbol.strip().upper()
        max_q_age = self.quote_max_age_s if quote_max_age_s is None else float(quote_max_age_s)
        max_n_age = self.news_max_age_s if news_max_age_s is None else float(news_max_age_s)
        blockers: list[str] = []

        broker = self._expire_if_due((self._active_broker, "broker"), now_utc)
        if broker is None or broker.state is not HealthState.HEALTHY:
            blockers.append("broker_unhealthy")

        quote_stamp = self._quotes.get(sym)
        if (
            quote_stamp is None
            or not quote_stamp.fresh
            or (now_utc - quote_stamp.as_of).total_seconds() > max_q_age
        ):
            blockers.append("quote_missing_or_stale")

        news_status = self._expire_if_due(("news", "poll"), now_utc)
        sym_news = self._news.get(sym)
        if (
            (
                news_status is not None
                and news_status.state
                in (HealthState.UNHEALTHY, HealthState.PLAN_BLOCKED, HealthState.DISABLED)
            )
            or sym_news is None
            or not sym_news.fresh
            or (now_utc - sym_news.as_of).total_seconds() > max_n_age
        ):
            blockers.append("news_missing_or_stale")

        if not self._has_healthy_llm_route(now_utc):
            blockers.append("llm_unhealthy")

        return tuple(blockers)

    # ------------------------------------------------- Reporting & inspection

    def status(self, provider: str, capability: str) -> InputHealthStatus | None:
        self._ensure_loaded()
        now_utc = utc_datetime(self._now())
        return self._expire_if_due((provider, capability), now_utc)

    get_status = status

    def get_input_health(self) -> dict[str, InputHealthStatus]:
        """Return snapshot keyed by 'provider:capability' for alerts_reporting."""
        self._ensure_loaded()
        now_utc = utc_datetime(self._now())
        for key in list(self._statuses):
            self._expire_if_due(key, now_utc)
        return {st.key: st for st in self._statuses.values()}

    def summary_rows(self) -> list[dict[str, Any]]:
        """Return deterministic list of status dicts for morning brief and status dumps."""
        self.get_input_health()
        ordered = sorted(
            self._statuses.values(),
            key=lambda s: (not s.required_for_trading, s.provider, s.capability),
        )
        return [st.to_dict() for st in ordered]

    def format_brief_lines(self) -> list[str]:
        """Human-readable summary lines for Discord/Telegram morning brief."""
        self.get_input_health()
        lines: list[str] = []
        for st in sorted(
            self._statuses.values(),
            key=lambda s: (not s.required_for_trading, s.provider, s.capability),
        ):
            tier = "req" if st.required_for_trading else "opt"
            detail = (
                f" ({st.last_error_summary})"
                if st.last_error_summary and st.state is not HealthState.HEALTHY
                else ""
            )
            lines.append(f"[{tier}] {st.provider}.{st.capability}: {st.state.value}{detail}")
        return lines


InputHealthRegistry = ProviderHealthRegistry
