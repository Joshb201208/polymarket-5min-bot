"""Production evidence loader for the flagged options scheduler.

No model or broker order calls. F assembles evidence from the managed data
clients and A's no-order preview. Unknown inputs stay missing.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from stock_agent.broker import BrokerError
from stock_agent.fundamentals_service import release_time
from stock_agent.http_safety import SafeHttpError
from stock_agent.options_families import Family, Role, View
from stock_agent.options_funnel import (
    CandidateSnapshot, EventFacts, EvidenceRef, FlowNomination, NominationLike, TemplateFacts, ThesisFacts,
    VolFacts, cheap_forecast_meta, event_facts_from_orats, nominate_flow,
)
from stock_agent.options_ideas import DeskIdea, EntryProof, IdeaSource, ProofKind
from stock_agent.options_native_vol import NATIVE_VOL_MODEL, NativeVolProof
from stock_agent.options_registry import REGISTRY
from stock_agent.options_select import Selection
from stock_agent.options_tables import CONDOR_ETFS, FEE_PER_CONTRACT
from stock_agent.orats_client import BudgetPriority, OratsTier, StalenessLabel
from stock_agent.uw_client import FlowAlert, UWError

_ET = ZoneInfo("America/New_York")
_FINNHUB = "https://finnhub.io/api/v1/calendar/earnings"
_LONG_VOL = (Family.LONG_STRADDLE, Family.LONG_STRANGLE)
_RICH = {
    Family.PUT_CREDIT_SPREAD: View.BULLISH,
    Family.CALL_CREDIT_SPREAD: View.BEARISH,
    Family.IRON_CONDOR: View.RANGE,
}
_OBSERVATION_LIMIT = timedelta(seconds=120)
_CALENDAR_TTL = timedelta(minutes=3)
_FORECAST_LIMIT = timedelta(days=1)
_MACRO_BUFFER = timedelta(hours=1)
_MACRO_TIMES = {"CPI": "08:30", "Jobs (NFP)": "08:30", "FOMC": "14:00"}
_OTHER_WHAM_TYPES = {None, "other", "PCE", "ISM", "Retail Sales", "JOLTS", "Powell"}


@dataclass(frozen=True)
class _Earnings:
    day: date
    timing: str | None
    conflicting_date: bool = False


@dataclass(frozen=True)
class _RichVol:
    facts: VolFacts
    next_earnings: date | None
    event_exit_at: datetime | None
    earnings_sessions: int | None
    ma20: float | None


def _wham_hazard(rows, *, now: datetime, through: date) -> bool | None:
    """True = hazardous, False = complete clear calendar, None = unknown."""
    today = now.astimezone(_ET).date()
    required = {today + timedelta(days=i) for i in range((through - today).days + 1)
                if (today + timedelta(days=i)).weekday() < 5}
    by_day = {}
    for day, kind, when in rows:
        if day not in required:
            continue
        if day in by_day or kind not in _MACRO_TIMES and kind not in _OTHER_WHAM_TYPES:
            return None
        by_day[day] = kind, when
    if not required or set(by_day) != required:
        return None
    for day, (kind, when) in by_day.items():
        if kind not in _MACRO_TIMES:
            continue
        if when != _MACRO_TIMES[kind]:
            return None
        release = datetime.combine(day, time.fromisoformat(when), _ET)
        if now < release + _MACRO_BUFFER:
            return True
    return False


class OptionsSnapshotService:
    def __init__(self, *, config, orats, uw, options, ledger, prices, research_store,
                 clock: Callable[[], datetime], http, short_vol_brake=None, native=None):
        self.config, self.orats, self.uw, self.options, self.ledger = config, orats, uw, options, ledger
        self.http, self.clock = http, clock
        self.prices, self._short_vol_brake = prices, short_vol_brake
        self.native = native
        self._calendar: dict[str, _Earnings | None] = {}
        self._calendar_at: datetime | None = None
        self._calendar_lock = asyncio.Lock()
        self._flows: dict[str, FlowAlert] = {}
        self._reasons: dict[str, str] = {}

    def reason(self, nomination: NominationLike) -> str:
        return self._reasons.get(nomination.key, "no_verified_setup")

    def _reason(self, nomination: NominationLike, reason: str) -> None:
        self._reasons.pop(nomination.key, None)
        self._reasons[nomination.key] = reason
        if len(self._reasons) > 512:
            del self._reasons[next(iter(self._reasons))]

    async def poll(self, *, symbols: Iterable[str], now: datetime, deadline: datetime) -> tuple[FlowNomination, ...]:
        """Budgeted positioning nominations, never permission to trade."""
        universe = tuple(dict.fromkeys(symbols))[:96]
        if not universe or not getattr(self.config, "UNUSUAL_WHALES_ENABLED", False) or now >= deadline:
            return ()
        try:
            async with asyncio.timeout((deadline - now).total_seconds()):
                rows = await self.uw.flow_alerts(universe, since=now - timedelta(minutes=5))
        except (UWError, TimeoutError, ValueError):
            return ()
        now = self.clock()
        self._flows = {k: row for k, row in self._flows.items() if now - row.observed_at < timedelta(minutes=5)}
        nominations = nominate_flow(rows, universe, now)
        keys = {n.key for n in nominations}
        self._flows.update({f"uw_flow:{row.event_id}": row for row in rows if f"uw_flow:{row.event_id}" in keys})
        self._flows = dict(tuple(self._flows.items())[-300:])
        return nominations

    async def _update_calendar(self) -> bool:
        if not self.config.FINNHUB_API_KEY:
            return False
        async with self._calendar_lock:
            now = self.clock()
            if self._calendar_at is not None and timedelta(0) <= now - self._calendar_at < _CALENDAR_TTL:
                return True
            today = now.astimezone(_ET).date()
            try:
                response = await self.http.get(_FINNHUB, params={
                    "from": today.isoformat(), "to": (today + timedelta(days=65)).isoformat(),
                }, timeout=4.0)
                if response.status_code != 200 or len(response.content) > 2 * 1024 * 1024:
                    return False
                body = response.json()
            except (httpx.HTTPError, ValueError):
                return False
            rows = body.get("earningsCalendar") if isinstance(body, dict) else None
            if not isinstance(rows, list) or len(rows) > 12_000:
                return False
            events: dict[str, _Earnings | None] = {}
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
                    continue
                try:
                    day = date.fromisoformat(row.get("date", ""))
                except (TypeError, ValueError):
                    continue
                if day < today or day > today + timedelta(days=65):
                    continue
                sym, timing = row["symbol"], row.get("hour")
                if timing not in ("amc", "bmo", "dmh"):
                    timing = None
                event = _Earnings(day, timing)
                prior = events.get(sym)
                if prior is None:
                    events[sym] = event
                elif day != prior.day:
                    events[sym] = replace(min(prior, event, key=lambda e: e.day), conflicting_date=True)
                elif day == prior.day and prior.timing != timing:
                    events[sym] = replace(prior, timing=None)
            self._calendar, self._calendar_at = events, self.clock()
            return True

    async def earnings(self, symbol: str) -> tuple[bool, date | None]:
        if symbol in CONDOR_ETFS:
            return True, None  # these index trackers do not have issuer earnings
        listed = self._calendar.get(symbol) if await self._update_calendar() else None
        dates = [listed.day] if listed else []
        if self.orats.enabled:
            try:
                observed = await self.orats.get_cores([symbol])
                core = observed.data.get(symbol)
                now = self.clock()
                if (core and core.next_ern and core.updated_at and observed.fetched_at and not observed.truncated
                        and core.updated_at <= observed.fetched_at <= now
                        and timedelta(0) <= now - core.updated_at < _FORECAST_LIMIT
                        and core.next_ern >= now.astimezone(_ET).date()):
                    dates.append(core.next_ern)
            except SafeHttpError:
                pass
        # A may tighten a persisted cutoff on a single newly seen earlier date.
        # New credit nomination still requires both independent sources.
        return (True, min(dates)) if dates else (False, None)

    async def options_vol(self, symbol, quotes, now):
        if symbol in CONDOR_ETFS:
            return await self.orats.desk_vol_hook(symbol, quotes, now)
        listed = self._calendar.get(symbol) if await self._update_calendar() else None
        return await self.orats.desk_vol_hook(
            symbol, quotes, now, confirmed_next_earn=listed.day if listed else None,
            confirmed_next_earn_tod=listed.timing if listed else None,
        )

    async def _event(self, symbol: str, now: datetime) -> tuple[EventFacts | None, str]:
        if not self.orats.enabled:
            return None, "orats_missing_key" if getattr(self.config, "ORATS_ENABLED", False) else "orats_disabled"
        if not self.config.FINNHUB_API_KEY:
            return None, "finnhub_missing_key"
        if not await self._update_calendar():
            return None, "earnings_calendar_unavailable"
        listed = self._calendar.get(symbol)
        if listed is None or listed.timing is None or listed.conflicting_date or self._calendar_at is None:
            return None, "event_unconfirmed"
        days = self.options.calendar.trading_days_between(now.astimezone(_ET).date(), listed.day)
        if days not in (1, 2, 3) or self.options.calendar.session_on(listed.day) is None:
            return None, "event_outside_entry_window"
        try:
            cores, quotes = await asyncio.gather(self.orats.get_cores([symbol]), self.orats.get_summaries([symbol]))
        except SafeHttpError:
            return None, "orats_earnings_unavailable"
        if (cores.truncated or quotes.truncated or cores.fetched_at is None or quotes.fetched_at is None
                or symbol not in cores.data or symbol not in quotes.data):
            return None, "orats_earnings_unavailable"
        core, summary = cores.data[symbol], quotes.data[symbol]
        confirmed = release_time(listed.day, listed.timing)
        ref = EvidenceRef(f"finnhub:{symbol}:{listed.day}:{listed.timing}", self._calendar_at,
                          self._calendar_at, self._calendar_at + _CALENDAR_TTL)
        facts = event_facts_from_orats(
            symbol=symbol, core=core, summary=summary, core_fetched_at=cores.fetched_at,
            summary_fetched_at=quotes.fetched_at, calendar_evidence=ref, event_id=ref.key,
            confirmed_at=confirmed, confirmed_tod=listed.timing, sessions_until=days, now=self.clock(),
            verified_delay_seconds=900 if self.orats.latched_tier is OratsTier.DELAYED else 0,
        )
        return (facts, "event_ready") if facts else (None, "orats_event_stale_or_unmatched")

    async def _macro_hazard(self, symbol: str, now: datetime, through: date) -> bool | None:
        try:
            env = await self.orats.get_wham([symbol])
            row = env.data.get(symbol)
            if (row and not env.truncated and env.label is StalenessLabel.FRESH and row.quote_at is not None
                    and timedelta(0) <= now - row.quote_at <= timedelta(minutes=65)
                    and row.trade_date == now.astimezone(_ET).date()):
                decision = _wham_hazard(row.calendar, now=now, through=through)
                if decision is not None:
                    return decision
        except SafeHttpError:
            pass
        return self._official_macro_hazard(now, through)

    @staticmethod
    def _official_macro_hazard(now: datetime, through: date) -> bool | None:
        try:
            from stock_agent import macro_calendar
        except ImportError:
            return None
        if macro_calendar.is_valid(now, through=through):
            return any(
                now < event.at + _MACRO_BUFFER
                for event in macro_calendar.next_events(now - _MACRO_BUFFER, through=through)
            )
        return None

    async def _native_probes(
        self, symbol: str, now: datetime, expiry: datetime, *, credit: bool, cheap: bool,
    ) -> tuple[NativeVolProof, EvidenceRef, EvidenceRef, float | None] | None:
        if self.native is None or not (credit or cheap):
            return None
        today = now.astimezone(_ET).date()
        index = symbol == "XSP"
        hold = self._sessions_forward(today, 12 if cheap else 7)
        if hold is None:
            return None
        calendar_id = ""
        macro = None
        release = None
        cal_expiry = expiry
        cal_at = now
        if index:
            if self._official_macro_hazard(now, hold) is not False:
                return None
            macro = hold
            calendar_id = f"official-macro:{today}:{hold}"
        elif cheap and symbol in CONDOR_ETFS:
            calendar_id = f"qualified-etf-no-issuer-release:{symbol}:{today}"
        if not index and symbol not in CONDOR_ETFS:
            if not await self._update_calendar() or self._calendar_at is None:
                return None
            listed = self._calendar.get(symbol)
            if (listed is None or listed.timing not in ("amc", "bmo") or listed.conflicting_date
                    or self.options.calendar.session_on(listed.day) is None):
                return None
            distance = self.options.calendar.trading_days_between(today, listed.day)
            if distance is None or distance <= (12 if cheap else 9):
                return None
            release = listed.day
            finnhub = f"finnhub:{symbol}:{release}:{listed.timing}"
            calendar_id = f"{finnhub}+{calendar_id}" if calendar_id else finnhub
            cal_at = self._calendar_at
            cal_expiry = min(expiry, cal_at + _CALENDAR_TTL)
        if not calendar_id:
            return None
        try:
            bundle = await self.native.vol_bundle(symbol, now)
        except (BrokerError, SafeHttpError, TimeoutError):
            return None
        now = self.clock()
        previous = self.options.calendar.previous_session(today)
        if (bundle is None or bundle.symbol != symbol or bundle.series_source_symbol != symbol
                or bundle.policy_version != NATIVE_VOL_MODEL or bundle.sec_type != ("IND" if index else "STK")
                or bundle.iv_window_sessions != 252 or previous is None or bundle.latest_completed_session != previous.date
                or bundle.spot.symbol != symbol or bundle.spot.sec_type != bundle.sec_type
                or bundle.spot.market_data_type != 1 or bundle.spot.grade != "realtime"
                or bundle.spot.connection_epoch != getattr(self.options.broker, "connection_generation", None)
                or bundle.spot.quote_clock_source != "ibkr_gateway" or (index and bundle.spot.exchange != "CBOE")
                or not bundle.spot.gateway_observed_at <= bundle.fetched_at <= now
                or not bundle.iv30_gateway_observed_at <= bundle.fetched_at):
            return None
        end = min(expiry, cal_expiry, bundle.expires_at, bundle.spot.gateway_observed_at + timedelta(seconds=30),
                  bundle.iv30_gateway_observed_at + timedelta(seconds=30))
        if now >= end:
            return None
        ref = EvidenceRef(f"{NATIVE_VOL_MODEL}:{symbol}:{bundle.iv30_gateway_observed_at.isoformat()}",
                          bundle.iv30_gateway_observed_at, bundle.fetched_at, end)
        calendar = EvidenceRef(calendar_id, cal_at, cal_at, end)
        proof = NativeVolProof(symbol, bundle.iv30, bundle.rv30_proxy, bundle.iv_pct_1y, bundle.iv_sample_count,
                               bundle.rv_return_count, ref.observed_at, end, calendar_id, release,
                               macro, underlier_id=bundle.spot.con_id, connection_epoch=bundle.spot.connection_epoch)
        return proof, ref, calendar, bundle.ma20

    def _sessions_forward(self, today: date, count: int) -> date | None:
        day = today
        for _ in range(count):
            session = self.options.calendar.next_session(day)
            if session is None:
                return None
            day = session.date
        return day

    async def _surface(self, symbol: str, expiry: datetime) -> tuple[tuple[VolFacts, date | None] | None, str]:
        etf = symbol in CONDOR_ETFS
        if not self.orats.enabled:
            reason = "orats_missing_key" if getattr(self.config, "ORATS_ENABLED", False) else "orats_disabled"
            return None, reason
        if not etf and not await self._update_calendar():
            return None, "earnings_calendar_unavailable"
        try:
            priority = BudgetPriority.P2_SCAN
            ce, se, re = await asyncio.gather(self.orats.get_cores([symbol], priority=priority),
                                              self.orats.get_summaries([symbol], priority=priority),
                                              self.orats.get_ivrank([symbol], priority=priority))
        except SafeHttpError:
            return None, "orats_surface_unavailable"
        core, summary, rank = ce.data.get(symbol), se.data.get(symbol), re.data.get(symbol)
        now = self.clock()
        if (not core or not summary or not rank or not core.updated_at or not summary.quote_at or not rank.updated_at
                or any(env.truncated or env.fetched_at is None or env.fetched_at > now for env in (ce, se, re))
                or not (core.updated_at <= ce.fetched_at and summary.quote_at <= se.fetched_at
                        and rank.updated_at <= re.fetched_at)
                or not (timedelta(0) <= now - core.updated_at < _FORECAST_LIMIT
                        and timedelta(0) <= now - rank.updated_at < _FORECAST_LIMIT)):
            return None, "orats_surface_unavailable"
        delay = 900 if self.orats.latched_tier is OratsTier.DELAYED else 0
        if not delay <= (now - summary.quote_at).total_seconds() < delay + 120:
            return None, "orats_surface_stale"
        implied, forecast = core.or_iv_xern_20d, core.or_fcst_20d
        if (implied is None or forecast is None or rank.iv_pct_1y is None
                or not (0 < implied <= 5 and 0 < forecast <= 5 and 0 <= rank.iv_pct_1y <= 100)):
            return None, "orats_surface_unavailable"
        expiry = min(expiry, summary.quote_at + timedelta(seconds=delay + 120),
                     core.updated_at + _FORECAST_LIMIT, rank.updated_at + _FORECAST_LIMIT)
        today = now.astimezone(_ET).date()
        earnings = None
        if not etf:
            listed = self._calendar.get(symbol)
            if not listed or not core.next_ern or core.next_ern < today or self._calendar_at is None:
                return None, "event_unconfirmed"
            earnings = min(listed.day, core.next_ern)
            expiry = min(expiry, self._calendar_at + _CALENDAR_TTL)
        if now >= expiry:
            return None, "orats_surface_stale"
        evidence = EvidenceRef(
            f"orats:ex-earnings-20s:{symbol}:{summary.quote_at.isoformat()}:"
            f"{core.updated_at.isoformat()}:{rank.updated_at.isoformat()}",
            summary.quote_at, max(ce.fetched_at, se.fetched_at, re.fetched_at), expiry,
        )
        facts = VolFacts(evidence, True, True, False, rank.iv_pct_1y, implied, forecast, core.or_hv_20d,
                         verified_delay_seconds=delay, ex_earnings_iv_pair=True, forecast_asof=core.updated_at)
        return (facts, earnings), "orats_surface_ready"

    def _cheap_vol(self, surface: tuple[VolFacts, date | None], now: datetime) -> tuple[VolFacts | None, str]:
        facts, earnings = surface
        if facts.iv_pct_1y > 40 or facts.forecast < max(facts.implied * 1.10, facts.implied + .02):
            return None, "no_verified_setup"
        through = self._sessions_forward(now.astimezone(_ET).date(), 12)
        if through is None:
            return None, "earnings_calendar_unavailable"
        if earnings is not None and earnings <= through:
            return None, "cheap_vol_earnings_overlap"
        return replace(facts, hazard_free=True), "cheap_vol_ready"

    async def _rich_vol(self, symbol: str, now: datetime,
                        surface: tuple[VolFacts, date | None]) -> tuple[_RichVol | None, str]:
        facts, earnings = surface
        if facts.iv_pct_1y < 55 or facts.implied < max(facts.forecast * 1.12, facts.forecast + .03):
            return None, "no_verified_setup"
        book = self.ledger.last_snapshot()
        if self._short_vol_brake is None or book is None:
            return None, "short_vol_brake_unknown"
        brake = await self._short_vol_brake(now=now, snapshot=book)
        if brake is not False:
            return None, "short_vol_halted" if brake is True else "short_vol_brake_unknown"
        today = now.astimezone(_ET).date()
        event_exit_at, sessions = None, None
        if earnings is None:
            through = self._sessions_forward(today, 7)
            hazard = await self._macro_hazard(symbol, now, through) if through else None
            if hazard is not False:
                return None, "macro_release_buffer" if hazard else "macro_calendar_unavailable"
        else:
            hold_end = self._sessions_forward(today, 7)
            if hold_end is None:
                return None, "event_unconfirmed"
            if earnings <= hold_end:
                return None, "earnings_overlap"
            preceding = self.options.calendar.previous_session(earnings)
            sessions = self.options.calendar.trading_days_between(today, earnings)
            if preceding is None or sessions is None or sessions <= 7:
                return None, "event_unconfirmed"
            event_exit_at = preceding.closes_at
        bars = (await self.prices.get_daily_bars([symbol], sessions=20, end_date=today - timedelta(days=1))).get(
            symbol, ())
        last = self.options.calendar.previous_session(today)
        ma20 = None
        if (last and len(bars) == 20 and bars[-1].session_date == last.date
                and all(math.isfinite(float(b.close)) and b.close > 0 for b in bars)):
            ma20 = sum(float(b.close) for b in bars) / 20
        # Trend uses the same underlier quote as A's verified preview; the
        # completed MA can be absent only when a current thesis supplies bias.
        if self.clock() >= facts.evidence.expires_at:
            return None, "orats_surface_stale"
        return _RichVol(replace(facts, hazard_free=True), earnings, event_exit_at, sessions, ma20), "rich_vol_ready"

    def _thesis(self, symbol: str, now: datetime, expiry: datetime) -> ThesisFacts | None:
        verdict = self.options.gate.is_entry_eligible(symbol, now)
        direction = str(verdict.direction or "").lower()
        if (not verdict.thesis_id or verdict.generated_at is None or direction not in ("buy", "bearish")
                or type(verdict.raw_conviction) is not int or not 7 <= verdict.raw_conviction <= 10
                or type(verdict.effective_conviction) is not int or not 7 <= verdict.effective_conviction <= 10
                or {"stale_or_invalid_thesis", "unverified_thesis", "invalid_clock"}.intersection(verdict.reasons)):
            return None
        return ThesisFacts(
            EvidenceRef(verdict.thesis_id, verdict.generated_at, now, expiry), verdict.thesis_id,
            verdict.ok, True, "bullish" if direction == "buy" else "bearish", verdict.effective_conviction,
        )

    async def load(self, nomination: NominationLike, *, deadline: datetime) -> CandidateSnapshot | None:
        symbol = nomination.symbol
        settings = self.options.settings
        if not settings.desk_enabled or not settings.engine_v2 or not symbol:
            return None
        now = self.clock()
        session = now.astimezone(_ET).date()
        expiry = min(deadline, now + _OBSERVATION_LIMIT)
        self._reason(nomination, "no_verified_setup")
        families = settings.families
        event, reason = None, "no_verified_setup"
        long_vol = tuple(f for f in _LONG_VOL if f.value in families)
        provider_nomination = nomination.source not in {"news", "uw_flow"}
        if long_vol and provider_nomination and symbol != "XSP":
            event, reason = await self._event(symbol, now)
        self._reason(nomination, reason)
        probes: list[tuple[Family, View, DeskIdea]] = []
        if event and event.implied_evidence and event.history_evidence:
            event_expiry = min(expiry, event.evidence.expires_at,
                               event.implied_evidence.expires_at, event.history_evidence.expires_at)
            for family in long_vol:
                probes.append((family, View.LONG_VOL, self._event_preview(symbol, family, event, now, event_expiry)))
        # News is not reclassified as research, and UW always requires F's
        # independent active thesis plus a current exact alert ID.
        thesis = self._thesis(symbol, now, expiry) if nomination.source != "news" and symbol != "XSP" else None
        direction_match = (thesis and thesis.gate_ok and (nomination.direction is None or nomination.source == "uw_flow"
                           or nomination.direction.lower() in {
                               thesis.view, "buy" if thesis.view == "bullish" else "bearish",
                           }))
        if direction_match and (nomination.source != "uw_flow" or nomination.key in self._flows):
            assert thesis is not None
            view = View(thesis.view)
            paths = (Family.CALL_DEBIT_SPREAD, Family.LONG_CALL) if view == View.BULLISH else (
                Family.PUT_DEBIT_SPREAD, Family.LONG_PUT,
            )
            for family in paths:
                minimum = 9 if family in (Family.LONG_CALL, Family.LONG_PUT) else 8
                if family.value not in families or (thesis.effective_conviction or 0) < minimum:
                    continue
                proof = EntryProof(ProofKind.EQUITY_THESIS, 1, symbol, view, (family,),
                                   {}, (thesis.thesis_id,), thesis.evidence.observed_at,
                                   expiry, thesis_id=thesis.thesis_id, effective_conviction=thesis.effective_conviction)
                probes.append((family, view, DeskIdea(nomination.key, IdeaSource(nomination.source), symbol,
                                                      Role.DIRECTIONAL, proof, 0, now, expiry, family_hint=family)))
        rich, rich_facts, cheap = None, None, None
        native_cap = bool(getattr(getattr(getattr(self.options, "broker", None), "capabilities", None),
                                  "native_vol_history", False))
        credit = tuple((family, view) for family, view in _RICH.items() if family.value in families
                       and (family is not Family.IRON_CONDOR or symbol in ({"XSP"} if native_cap else CONDOR_ETFS))
                       and not (native_cap and symbol in CONDOR_ETFS))
        native_probes: dict[Family, tuple[NativeVolProof, EvidenceRef, EvidenceRef, float | None]] = {}
        if (credit or long_vol) and provider_nomination:
            surface, surface_reason = (
                (None, "native_index_evidence_required") if native_cap and symbol == "XSP"
                else await self._surface(symbol, expiry)
            )
            if surface is None and not probes:
                self._reason(nomination, surface_reason)
            if surface is not None and credit:
                rich, rich_reason = await self._rich_vol(symbol, now, surface)
                if rich is None and not probes:
                    self._reason(nomination, rich_reason)
            if surface is not None and long_vol:
                cheap, cheap_reason = self._cheap_vol(surface, now)
                if cheap is None and not probes and (not credit or cheap_reason != "no_verified_setup"):
                    self._reason(nomination, cheap_reason)
            if surface is None and native_cap:
                if self.native is None and not probes:
                    self._reason(nomination, "native_vol_adapter_unavailable")
                for is_credit, paths in (
                    (True, credit), (False, tuple((f, View.LONG_VOL) for f in long_vol if symbol != "XSP")),
                ):
                    if not paths or self.clock() >= expiry:
                        continue
                    if is_credit:
                        book = self.ledger.last_snapshot()
                        if (self._short_vol_brake is None or book is None
                                or await self._short_vol_brake(now=self.clock(), snapshot=book) is not False):
                            continue
                    candidate = await self._native_probes(symbol, self.clock(), expiry, credit=is_credit,
                                                          cheap=not is_credit)
                    if candidate is None:
                        if not probes and self.native is not None:
                            self._reason(nomination, "native_vol_evidence_unavailable")
                        continue
                    n, ref, cal, _ = candidate
                    for family, view in paths:
                        t = self.clock()
                        if not n.allows(family, t):
                            continue
                        kind = ProofKind.VOL_RICH if is_credit else ProofKind.VOL_CHEAP
                        role = Role.INCOME if is_credit else Role.VOLATILITY
                        proof = EntryProof(kind, 1, symbol, view, (family,), {}, (ref.key, cal.key),
                                           max(ref.observed_at, cal.observed_at), n.expires_at, native_vol=n)
                        probes.append((family, view, DeskIdea(
                            nomination.key, IdeaSource(nomination.source), symbol, role, proof, 0, t, n.expires_at,
                            family_hint=family,
                        )))
                        native_probes[family] = candidate
            if cheap is not None:
                ref = cheap.evidence
                for family in long_vol:
                    proof = EntryProof(ProofKind.VOL_CHEAP, 1, symbol, View.LONG_VOL, (family,), {}, (ref.key,),
                                       ref.observed_at, ref.expires_at)
                    probes.append((family, View.LONG_VOL, DeskIdea(
                        nomination.key, IdeaSource(nomination.source), symbol, Role.VOLATILITY, proof, 0, now,
                        ref.expires_at, family_hint=family, meta=cheap_forecast_meta(cheap, ref.expires_at),
                    )))
        if rich is not None:
            for family, view in credit:
                ref = rich.facts.evidence
                proof = EntryProof(ProofKind.VOL_RICH, 1, symbol, view, (family,), {}, (ref.key,),
                                   ref.observed_at, ref.expires_at)
                probes.append((family, view, DeskIdea(nomination.key, IdeaSource(nomination.source), symbol,
                                                      Role.INCOME, proof, 0, now, ref.expires_at, family_hint=family)))
        templates = []
        for family, view, probe in probes:
            if any(t.family == family.value for t in templates):
                continue
            if self.clock() >= expiry:
                break
            if self.clock() >= probe.expires_at:
                continue
            result = await self.options.preview(symbol, family, view, idea=probe)
            if isinstance(result, Selection):
                native_probe = native_probes.get(family) if probe.proof.native_vol is not None else None
                if native_probe is not None:
                    template = self._template(nomination, result, None, thesis, probe.expires_at,
                                              kind=probe.proof.kind, native=native_probe)
                    if template:
                        templates.append(template)
                    continue
                if family in _RICH:
                    assert rich is not None
                    if (rich.next_earnings is not None and rich.next_earnings <= result.expiry
                            and getattr(self.config, "MODE", None) != "PAPER"):
                        self._reason(nomination, "earnings_overlap")
                        continue
                    if rich_facts is None:
                        trend = result.spot / rich.ma20 - 1 if rich.ma20 else None
                        rich_facts = replace(rich.facts, trend_vs_ma20=trend)
                template = self._template(nomination, result, event, thesis, probe.expires_at,
                                          kind=probe.proof.kind, cheap=cheap,
                                          rich=rich_facts if family in _RICH else None,
                                          credit=rich if family in _RICH else None)
                if template:
                    templates.append(template)
            else:
                self._reason(nomination, "preview_" + result.reason)
        if not templates:
            return None
        self._reason(nomination, "snapshot_ready")
        return CandidateSnapshot(symbol, session, now, expiry, tuple(templates), thesis=thesis, event=event,
                                 vol=cheap or rich_facts,
                                 flow=self._flows.get(nomination.key))

    @staticmethod
    def _event_preview(symbol: str, family: Family, ev: EventFacts, now: datetime, expiry: datetime) -> DeskIdea:
        # Preview-only input, never queued or used as the submitted proof. The
        # final F predicates are constructed only after this preview succeeds.
        assert ev.implied_evidence is not None and ev.history_evidence is not None
        refs = (ev.evidence, ev.implied_evidence, ev.history_evidence)
        proof = EntryProof(ProofKind.EVENT_VOL, 1, symbol, View.LONG_VOL, (family,), {}, tuple(r.key for r in refs),
                           max(r.observed_at for r in refs), expiry, event_at=ev.event_at)
        return DeskIdea(ev.event_id, IdeaSource.ORATS_SCAN, symbol, Role.VOLATILITY, proof, 0, now, expiry,
                        family_hint=family, meta={
                            "event_move": str(ev.median_abs_move),
                            "event_move_asof": ev.history_evidence.observed_at.isoformat(),
                            "event_implied_asof": ev.implied_evidence.observed_at.isoformat(),
                            "event_move_expires_at": expiry.isoformat(),
                        })

    def _template(self, nomination: NominationLike, sel: Selection, event: EventFacts | None, thesis: ThesisFacts | None,
                  expiry: datetime, *, kind: ProofKind, cheap: VolFacts | None = None,
                  rich: VolFacts | None = None, credit: _RichVol | None = None,
                  native: tuple[NativeVolProof, EvidenceRef, EvidenceRef, float | None] | None = None) \
            -> TemplateFacts | None:
        now, snapshot = self.clock(), self.ledger.last_snapshot()
        if (now >= expiry or not snapshot or not timedelta(0) <= now - snapshot.as_of < _OBSERVATION_LIMIT
                or snapshot.quality != "live" or sel.underlying in snapshot.blocked_symbols):
            return None
        symbol = sel.underlying
        intents = tuple(i for i in self.ledger.list_intents(symbol=symbol) if not i.terminal)
        open_stock_buy = (any(i.side == "buy" for i in intents)
                          or any(o.symbol == symbol and o.side == "buy" for o in snapshot.open_orders))
        open_stock_exit = (any(i.side == "sell" for i in intents)
                           or any(o.symbol == symbol and o.side == "sell" and o.type != "stop"
                                  for o in snapshot.open_orders))
        existing = any(s.underlying == symbol for s in self.options.live())
        delta = sel.greeks.get("delta")
        is_event = kind is ProofKind.EVENT_VOL
        cheap = cheap if kind is ProofKind.VOL_CHEAP else None
        buffer = (self.options.calendar.trading_days_between(event.event_at.astimezone(_ET).date(), sel.expiry)
                  if event and is_event else 0)
        debit_fraction = ((sel.ladder_ps[-1] + FEE_PER_CONTRACT * sum(l.ratio for l in sel.legs) / 100) / sel.spot
                          if is_event else sel.ladder_ps[-1] / sel.spot if cheap or native and kind == ProofKind.VOL_CHEAP
                          else None)
        # In-policy edge starts at .75; additional margin to the cap improves
        # rank. Hard source/quote/conflict gates are independent of these scores.
        edge = 0.0
        if is_event and event and debit_fraction and event.median_abs_move > 0:
            headroom = 1 - max(event.implied_move * 1.10, debit_fraction * 1.05) / event.median_abs_move
            edge = max(0.0, min(1.0, .75 + headroom))
        elif cheap is not None:
            threshold = max(cheap.implied * 1.10, cheap.implied + .02)
            edge = max(0.0, min(1.0, .75 + (cheap.forecast - threshold) / threshold))
        elif rich is not None:
            condor = sel.family is Family.IRON_CONDOR
            threshold = max(rich.forecast * (1.15 if condor else 1.12), rich.forecast + (.04 if condor else .03))
            edge = max(0.0, min(1.0, .75 + (rich.implied - threshold) / threshold))
        elif native is not None:
            evidence = native[0]
            if kind == ProofKind.VOL_CHEAP:
                threshold = max(evidence.iv30 * 1.10, evidence.iv30 + .02)
                edge = min(1.0, .75 + (evidence.rv30 - threshold) / threshold)
            else:
                condor = sel.family is Family.IRON_CONDOR
                threshold = max(evidence.rv30 * (1.15 if condor else 1.12), evidence.rv30 + (.04 if condor else .03))
                edge = min(1.0, .75 + (evidence.iv30 - threshold) / threshold)
        elif thesis is not None:
            edge = thesis.effective_conviction / 10
        evidence_quality = (.9 if (native is not None or is_event and event and not event.verified_delay_seconds
                                    or any(x is not None and not x.verified_delay_seconds for x in (cheap, rich))) else
                            .8 if is_event or thesis is not None or rich is not None or cheap is not None else 0.0)
        return TemplateFacts(
            family=sel.family.value, evidence=EvidenceRef(f"preview:{nomination.key}:{sel.family}", now, now, expiry),
            standard_tradable_contracts=sel.payoff.bounded, quote_checks_passed=True, risk_book_fresh=True,
            orats_greeks=native is None and REGISTRY[sel.family].needs_greeks, economics_after_cost_passed=True,
            # Legacy families use a validated directional template; R1 does
            # not add a Greek requirement to their existing authority.
            delta_agrees_with_research=not is_event or delta is not None and abs(delta) <= .15,
            group_conflict=existing, qualified_pending_stock_buy=open_stock_buy, stock_exit_working=open_stock_exit,
            edge_band=edge,
            execution_quality=max(0.0, min(1.0, 1 - sel.expected_friction_usd / max(1, sel.payoff.max_loss))),
            portfolio_fit=.8 if not (existing or open_stock_buy or open_stock_exit) else 0.0,
            evidence_quality=evidence_quality,
            event_expiry_buffer=buffer or 0, abs_net_delta=abs(delta) if delta is not None else None,
            worst_debit_fraction_of_spot=debit_fraction,
            no_earnings_through_expiry=credit is not None and (
                credit.next_earnings is None or credit.next_earnings > sel.expiry
            ),
            credit_earnings_date=credit.next_earnings if credit else None,
            credit_event_exit_at=credit.event_exit_at if credit else None,
            credit_earnings_sessions=credit.earnings_sessions if credit else None,
            long_vol_track="event" if is_event else "cheap" if kind is ProofKind.VOL_CHEAP else None,
            native_vol=native[0] if native else None,
            native_ref=native[1] if native else None,
            native_calendar_ref=native[2] if native else None,
            native_trend_vs_ma20=sel.spot / native[3] - 1 if native and native[3] else None,
        )
