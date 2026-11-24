"""Flag-gated ideas, not orders. Provider payloads never reach the strategist."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol
from zoneinfo import ZoneInfo

from stock_agent.options_families import Family
from stock_agent.options_native_vol import NativeVolProof
from stock_agent.uw_client import FlowAlert, PremiumTick

if TYPE_CHECKING:
    from stock_agent.options_ideas import DeskIdea
    from stock_agent.orats_client import OratsCoreRow, OratsSummaryRow
    from stock_agent.state_store import StateStore

_ET = ZoneInfo("America/New_York")
_BENCHMARKS = frozenset({"SPY", "QQQ", "IWM"})
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,9}", re.ASCII)
_SOURCES = frozenset({"equity_research", "news", "orats_scan", "uw_flow", "hedge", "overlay", "rescan"})
_PERSISTED_SOURCE_ALIASES = {"scan": "orats_scan", "market_move": "rescan", "research": "equity_research"}
_TEMPLATE = {
    "long_call": ("directional", "bullish"),
    "long_put": ("directional", "bearish"),
    "call_debit_spread": ("directional", "bullish"),
    "put_debit_spread": ("directional", "bearish"),
    "put_credit_spread": ("income", "bullish"),
    "call_credit_spread": ("income", "bearish"),
    "iron_condor": ("income", "range"),
    "long_straddle": ("volatility", "long_vol"),
    "long_strangle": ("volatility", "long_vol"),
    "protective_put": ("hedge", "protect"),
    "index_put_hedge": ("hedge", "protect"),
}
_DIRECTIONAL = frozenset(family for family, (role, _) in _TEMPLATE.items() if role == "directional")
_BUCKET = "options.funnel.strategist.v1"
_EVENT_HISTORY_MAX_AGE = timedelta(days=3)


class NominationLike(Protocol):
    @property
    def key(self) -> str: ...
    @property
    def source(self) -> str: ...
    @property
    def symbol(self) -> str | None: ...
    @property
    def story_id(self) -> str | None: ...
    @property
    def direction(self) -> str | None: ...


@dataclass(frozen=True)
class _NormalizedNomination:
    key: str
    source: str
    symbol: str
    story_id: str | None
    direction: str | None


@dataclass(frozen=True)
class FlowNomination:
    key: str
    symbol: str
    source: str = "uw_flow"
    story_id: str | None = None
    direction: str | None = None


@dataclass(frozen=True)
class EvidenceRef:
    """IDs enter proofs; only hashed IDs enter the strategist packet."""

    key: str
    observed_at: datetime
    available_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class ThesisFacts:
    evidence: EvidenceRef
    thesis_id: str
    gate_ok: bool
    active: bool
    view: str
    effective_conviction: int


@dataclass(frozen=True)
class NewsFacts:
    evidence: EvidenceRef
    canonical_story_id: str
    materiality: int
    same_issuer: bool
    primary_or_corroborated: bool


@dataclass(frozen=True)
class VolFacts:
    """Normalized input: percentile on 0–100 scale, vols as fractions."""

    evidence: EvidenceRef
    comparable_forecast: bool
    calendar_complete: bool
    hazard_free: bool
    iv_pct_1y: float
    implied: float
    forecast: float
    hv20: float | None
    trend_vs_ma20: float | None = None
    underlier_flow_z: float | None = None
    market_flow_z: float | None = None
    ex_event_iv20: float | None = None
    ex_event_iv60: float | None = None
    short_vol_halted: bool = False
    verified_delay_seconds: int = 0
    ex_earnings_iv_pair: bool = False
    forecast_asof: datetime | None = None


def cheap_forecast_meta(vol: VolFacts, expiry: datetime) -> dict[str, str]:
    if vol.forecast_asof is None:
        return {}
    return {
        "vol_forecast": str(vol.forecast),
        "vol_forecast_asof": vol.forecast_asof.isoformat(),
        "vol_forecast_expires_at": expiry.isoformat(),
    }


@dataclass(frozen=True)
class EventFacts:
    evidence: EvidenceRef
    event_id: str
    event_at: datetime
    timing_confirmed: bool
    sessions_until: int
    prior_comparable_count: int
    median_abs_move: float
    implied_move: float
    implied_evidence: EvidenceRef | None = None
    verified_delay_seconds: int = 0
    history_evidence: EvidenceRef | None = None


@dataclass(frozen=True)
class HedgeFacts:
    evidence: EvidenceRef
    reconciled: bool
    downside_reduced: bool
    no_beta_flip: bool
    stable_beta_observations: int = 0
    beta_fraction: float = 0
    completed_closes_below_ma: int = 0
    five_session_return: float = 0
    beta_reduction: float = 0
    downside_improvement: float = 0
    position_id: str | None = None
    verified_shares: int = 0
    mandate_verified: bool = False
    mandate_budget_ok: bool = False


@dataclass(frozen=True)
class TemplateFacts:
    """Trusted, template-specific measurements from policy preview, never the LLM."""

    family: str
    evidence: EvidenceRef
    standard_tradable_contracts: bool
    quote_checks_passed: bool
    risk_book_fresh: bool
    orats_greeks: bool
    economics_after_cost_passed: bool
    delta_agrees_with_research: bool
    group_conflict: bool
    qualified_pending_stock_buy: bool
    stock_exit_working: bool
    edge_band: float
    execution_quality: float
    portfolio_fit: float
    evidence_quality: float
    event_expiry_buffer: int = 0
    abs_net_delta: float | None = None
    worst_debit_fraction_of_spot: float | None = None
    no_earnings_through_expiry: bool = False
    credit_earnings_date: date | None = None
    credit_event_exit_at: datetime | None = None
    credit_earnings_sessions: int | None = None
    long_vol_track: str | None = None
    native_vol: NativeVolProof | None = None
    native_ref: EvidenceRef | None = None
    native_calendar_ref: EvidenceRef | None = None
    native_trend_vs_ma20: float | None = None


@dataclass(frozen=True)
class CondorRanking:
    """As-of membership in the certified 20-completed-session options-volume top 10."""

    evidence: EvidenceRef
    symbols: tuple[str, ...]


@dataclass(frozen=True)
class CandidateSnapshot:
    symbol: str
    session: date
    nominated_at: datetime
    expires_at: datetime
    templates: tuple[TemplateFacts, ...]
    thesis: ThesisFacts | None = None
    news: NewsFacts | None = None
    vol: VolFacts | None = None
    event: EventFacts | None = None
    hedge: HedgeFacts | None = None
    flow: FlowAlert | None = None
    condor_ranking: CondorRanking | None = None


@dataclass(frozen=True)
class StrategistPacket:
    candidate_id: str
    template_id: str
    proof_kind: str
    claims: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    score_band: int


@dataclass(frozen=True)
class _Checked:
    candidate_id: str
    family: str
    role: str
    view: str
    kind: str
    evidence: tuple[EvidenceRef, ...]
    predicates: tuple[str, ...]
    trigger: str
    score: float
    credit_earnings_date: date | None = None
    credit_event_exit_at: datetime | None = None


class Strategist(Protocol):
    """A preconfigured text-only route: one request, no tools or fallbacks.

    ``max_cost_microusd`` is the trusted maximum for the fixed token caps,
    inclusive of failure. The full reservation is retained, even on timeout.
    """

    @property
    def max_cost_microusd(self) -> int: ...

    async def choose(
        self, packet: StrategistPacket, *, max_input_tokens: int, max_output_tokens: int, deadline: datetime,
    ) -> object: ...


class Budget(Protocol):
    def reserve(self, candidate_id: str, session: date, ceiling_microusd: int, now: datetime) -> bool: ...


class StrategistBudget:
    """Atomic restart-safe attempt ledger, separate from equity/exit reserves."""

    def __init__(self, store: StateStore, *, session_usd: float = .25, weekly_usd: float = 1.25):
        self._store = store
        if not _between(session_usd, 0, .25) or not _between(weekly_usd, 0, 1.25):
            raise ValueError("invalid strategist budget")
        self._session_cap = int(Decimal(str(session_usd)) * 1_000_000)
        self._weekly_cap = int(Decimal(str(weekly_usd)) * 1_000_000)

    @classmethod
    def from_config(cls, store: StateStore, config) -> StrategistBudget:
        return cls(store, session_usd=getattr(config, "OPTIONS_STRATEGIST_SESSION_BUDGET_USD", .25),
                   weekly_usd=getattr(config, "OPTIONS_STRATEGIST_WEEKLY_BUDGET_USD", 1.25))

    def reserve(self, candidate_id: str, session: date, ceiling_microusd: int, now: datetime) -> bool:
        if (type(ceiling_microusd) is not int or not 0 < ceiling_microusd <= self._session_cap
                or not re.fullmatch(r"[a-f0-9]{40}", candidate_id) or session != now.astimezone(_ET).date()):
            return False
        day = session.isoformat()
        iso = session.isocalendar()
        week = f"{iso.year}-W{iso.week:02d}"
        with self._store.transaction() as db:
            row = db.execute("SELECT value_json FROM kv WHERE key=?", (_BUCKET,)).fetchone()
            ledger = json.loads(row[0]) if row else {"days": {}, "weeks": {}}
            daily = ledger["days"].setdefault(day, {})
            weekly = ledger["weeks"].get(week, 0)
            if (candidate_id in daily or len(daily) >= 12
                    or sum(daily.values()) + ceiling_microusd > self._session_cap
                    or weekly + ceiling_microusd > self._weekly_cap):
                return False
            daily[candidate_id] = ceiling_microusd
            ledger["weeks"][week] = weekly + ceiling_microusd
            db.execute(
                "INSERT INTO kv(key, value_json, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (_BUCKET, json.dumps(ledger, separators=(",", ":")), now.isoformat()),
            )
        return True


def _time(value: datetime) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _fresh(ref: EvidenceRef, now: datetime) -> bool:
    return (bool(ref.key) and all(_time(t) for t in (ref.observed_at, ref.available_at, ref.expires_at))
            and ref.observed_at <= ref.available_at <= now < ref.expires_at)


def _market_ref(ref: EvidenceRef | None, now: datetime, delay_seconds: int) -> EvidenceRef | None:
    # A loader may claim the 15m adjustment only after verifying the feed delay.
    # Both observation and availability keep their true timestamps.
    if ref is None or not _fresh(ref, now) or type(delay_seconds) is not int or delay_seconds not in {0, 900}:
        return None
    latency = (now - ref.observed_at).total_seconds()
    if not delay_seconds <= latency < delay_seconds + 120:
        return None
    expires = min(ref.expires_at, ref.observed_at + timedelta(seconds=delay_seconds + 120))
    return replace(ref, expires_at=expires)


def _history_ref(ref: EvidenceRef | None, now: datetime) -> EvidenceRef | None:
    if ref is None or not _fresh(ref, now) or now - ref.observed_at >= _EVENT_HISTORY_MAX_AGE:
        return None
    return replace(ref, expires_at=min(ref.expires_at, ref.observed_at + _EVENT_HISTORY_MAX_AGE))


def event_facts_from_orats(
    *, symbol: str, core: OratsCoreRow, summary: OratsSummaryRow,
    core_fetched_at: datetime, summary_fetched_at: datetime,
    calendar_evidence: EvidenceRef, event_id: str, confirmed_at: datetime,
    confirmed_tod: str, sessions_until: int, now: datetime, verified_delay_seconds: int = 0,
) -> EventFacts | None:
    """Bind corroborated event identity to published ORATS history and true quote time.

    The caller confirms the issuer release independently; a bundled VolInputs
    timestamp or Core's updated time cannot establish freshness of implied E.
    """
    if (not _time(confirmed_at) or not _time(now) or not _fresh(calendar_evidence, now)
            or not event_id or not now < confirmed_at or confirmed_tod not in {"bmo", "amc", "dmh"}
            or not 1 <= sessions_until <= 3 or not (symbol == core.symbol == summary.symbol)
            or core.next_ern != confirmed_at.astimezone(_ET).date() or core.next_ern_tod != confirmed_tod
            or not _time(core.updated_at) or not _time(summary.quote_at)):
        return None
    history = _history_ref(EvidenceRef(
        f"orats:earnings-history:{symbol}:{core.updated_at.isoformat()}", core.updated_at, core_fetched_at,
        core.updated_at + _EVENT_HISTORY_MAX_AGE,
    ), now)
    if type(verified_delay_seconds) is not int or verified_delay_seconds not in {0, 900}:
        return None
    implied = _market_ref(EvidenceRef(
        f"orats:implied-earnings:{symbol}:{summary.quote_at.isoformat()}", summary.quote_at, summary_fetched_at,
        summary.quote_at + timedelta(seconds=verified_delay_seconds + 120),
    ), now, verified_delay_seconds)
    if not history or not implied or not _between(summary.implied_earnings_move, .0001, 1):
        return None
    cutoff = core.updated_at.astimezone(_ET).date()
    moves: dict[date, float] = {}
    for record in core.past_earnings:
        value = record.abs_move
        if record.earn_date >= cutoff or not _between(value, 0, 1):
            continue
        if record.earn_date in moves and moves[record.earn_date] != value:
            return None
        moves[record.earn_date] = value
    if len(moves) < 6:
        return None
    return EventFacts(
        calendar_evidence, event_id, confirmed_at, True, sessions_until, len(moves),
        median(moves.values()), summary.implied_earnings_move, implied, verified_delay_seconds, history,
    )


def _condor_rank(s: CandidateSnapshot, now: datetime) -> EvidenceRef | None:
    ranking = s.condor_ranking
    if not ranking or not _fresh(ranking.evidence, now):
        return None
    ref = ranking.evidence
    if (now - ref.observed_at >= timedelta(days=10) or s.symbol not in ranking.symbols
            or not 1 <= len(ranking.symbols) <= 10 or len(set(ranking.symbols)) != len(ranking.symbols)
            or not all(_SYMBOL.fullmatch(symbol) for symbol in ranking.symbols)):
        return None
    return replace(ref, expires_at=min(ref.expires_at, ref.observed_at + timedelta(days=10)))


def _finite(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def _between(value: float | None, low: float, high: float) -> bool:
    return _finite(value) and low <= value <= high


def _flow_ok(row: FlowAlert, now: datetime) -> bool:
    return (_time(row.observed_at) and timedelta(0) <= now - row.observed_at <= timedelta(minutes=5)
            and row.occ is not None and row.multi_leg is False and row.premium >= 100_000
            and max(row.bid_premium or 0, row.ask_premium or 0) * 10 >= row.premium * 7)


def nominate_flow(alerts: Iterable[FlowAlert], universe: Iterable[str], now: datetime) -> tuple[FlowNomination, ...]:
    """One current single-leg flow nomination per allow-listed symbol; no side inference."""
    allowed = set(universe)
    winners: dict[str, FlowAlert] = {}
    for row in alerts:
        if row.symbol not in allowed or not _flow_ok(row, now):
            continue
        prior = winners.get(row.symbol)
        if prior is None or (row.observed_at, row.event_id) > (prior.observed_at, prior.event_id):
            winners[row.symbol] = row
    return tuple(FlowNomination(f"uw_flow:{r.event_id}", r.symbol)
                 for r in sorted(winners.values(), key=lambda x: x.symbol))


def ticker_flow_window(ticks: Iterable[PremiumTick], symbol: str, *, end: datetime) -> Decimal | None:
    """Use 24–30 distinct prior complete minutes; no Market Tide assumption."""
    if not _time(end):
        return None
    end = end.replace(second=0, microsecond=0)
    start = end - timedelta(minutes=30)
    minute: dict[datetime, Decimal] = {}
    for t in ticks:
        if t.symbol != symbol or t.incremental is not True or not start <= t.observed_at < end:
            continue
        key = t.observed_at.replace(second=0, microsecond=0)
        value = t.net_call - t.net_put
        if key in minute and minute[key] != value:
            return None
        minute[key] = value
    return sum(minute.values(), Decimal(0)) if len(minute) >= 24 else None


def robust_flow_z(value: Decimal | None, prior_same_window: Iterable[Decimal]) -> float | None:
    """Callers supply one point-in-time matched window per completed exchange session."""
    values = tuple(prior_same_window)[-20:]
    if value is None or len(values) < 15 or not value.is_finite() or not all(x.is_finite() for x in values):
        return None
    center = median(values)
    mad = median(abs(x - center) for x in values)
    if not mad:
        return None
    result = float(Decimal(".67449") * (value - center) / mad)
    return result if math.isfinite(result) else None


def _proof(s: CandidateSnapshot, t: TemplateFacts, now: datetime) -> tuple[str, tuple[EvidenceRef, ...], str] | None:
    family = t.family
    _, view = _TEMPLATE[family]
    thesis = s.thesis
    if family in _DIRECTIONAL:
        floor = 9 if family in {"long_call", "long_put"} else 8
        if (thesis and _fresh(thesis.evidence, now) and thesis.thesis_id and thesis.active is True
                and thesis.gate_ok is True and thesis.view == view and type(thesis.effective_conviction) is int
                and floor <= thesis.effective_conviction <= 10):
            return "equity_thesis", (thesis.evidence,), thesis.thesis_id
        return None
    if family in {"protective_put", "index_put_hedge"}:
        h = s.hedge
        if not h or not (_fresh(h.evidence, now) and h.reconciled is True and h.downside_reduced is True
                         and h.no_beta_flip is True and h.mandate_verified is True and h.mandate_budget_ok is True
                         and _between(h.downside_improvement, .10, 1)):
            return None
        if family == "protective_put" and h.position_id and h.verified_shares >= 100:
            return "protect_lot", (h.evidence,), h.position_id
        if (family == "index_put_hedge" and s.symbol in _BENCHMARKS and h.stable_beta_observations >= 45
                and (h.completed_closes_below_ma >= 2 or _between(h.five_session_return, -1, -.02))
                and _between(h.beta_fraction, .30, 10) and _between(h.beta_reduction, .10, .35)):
            return "hedge_beta", (h.evidence,), h.evidence.key
        return None
    if t.native_vol is not None:
        return _native_proof(s, t, now)
    if family in {"long_straddle", "long_strangle"} and t.long_vol_track != "cheap" and s.event:
        e = s.event
        implied_ref = _market_ref(e.implied_evidence, now, e.verified_delay_seconds)
        history_ref = _history_ref(e.history_evidence, now)
        if (_fresh(e.evidence, now) and e.event_id and e.timing_confirmed is True and _time(e.event_at)
                and now < e.event_at and 1 <= e.sessions_until <= 3 and t.event_expiry_buffer >= 3
                and e.prior_comparable_count >= 6 and _between(e.median_abs_move, .0001, 1)
                and _between(e.implied_move, .0001, e.median_abs_move / 1.10)
                and _between(t.worst_debit_fraction_of_spot, .0001, e.median_abs_move / 1.05)
                and implied_ref and history_ref):
            return "event_vol", (e.evidence, implied_ref, history_ref), e.event_id
        # The independent cheap track still requires its own clear calendar.
    v = s.vol
    vol_ref = _market_ref(v.evidence, now, v.verified_delay_seconds) if v else None
    if not (v and vol_ref and v.comparable_forecast is True and v.calendar_complete is True
            and v.hazard_free is True and _between(v.iv_pct_1y, 0, 100) and _between(v.implied, .0001, 5)
            and _between(v.forecast, .0001, 5)):
        return None
    if family in {"long_straddle", "long_strangle"}:
        if (t.long_vol_track != "event" and v.ex_earnings_iv_pair is True
                and _time(v.forecast_asof) and timedelta(0) <= now - v.forecast_asof < timedelta(days=1)
                and v.iv_pct_1y <= 40 and v.forecast >= max(v.implied * 1.10, v.implied + .02)
                and _between(t.worst_debit_fraction_of_spot, .0001, v.forecast * math.sqrt(10 / 252))):
            return "vol_cheap", (vol_ref,), "non_event_vol"
        return None
    condor = family == "iron_condor"
    floor, ratio, gap = (60, 1.15, .04) if condor else (55, 1.12, .03)
    if (t.orats_greeks is not True or v.short_vol_halted is not False
            or not (t.no_earnings_through_expiry is True or _credit_event_cutoff(s, t, now))
            or v.iv_pct_1y < floor or v.implied < max(v.forecast * ratio, v.forecast + gap)):
        return None
    trend = v.trend_vs_ma20
    current = (
        thesis.view if thesis and thesis.active is True and thesis.thesis_id
        and _fresh(thesis.evidence, now) and thesis.view in {"bullish", "bearish"} else None
    )
    strong = current is not None and type(thesis.effective_conviction) is int and thesis.effective_conviction >= 8
    refs = (vol_ref, thesis.evidence) if current is not None else (vol_ref,)
    if family == "put_credit_spread":
        aligned = current != "bearish" and (current == "bullish" or _finite(trend) and trend >= 0)
    elif family == "call_credit_spread":
        aligned = current != "bullish" and (current == "bearish" or _finite(trend) and trend <= 0)
    else:
        rank_ref = None if s.symbol in _BENCHMARKS else _condor_rank(s, now)
        aligned = ((s.symbol in _BENCHMARKS or rank_ref is not None)
                   and not strong and _between(trend, -.04, .04) and _between(t.abs_net_delta, 0, .12))
        if rank_ref is not None:
            refs += (rank_ref,)
    return ("vol_rich", refs, "rich_vol") if aligned else None


def _native_proof(s: CandidateSnapshot, t: TemplateFacts, now: datetime) -> tuple[str, tuple[EvidenceRef, ...], str] | None:
    n, ref, cal = t.native_vol, t.native_ref, t.native_calendar_ref
    if (n is None or ref is None or cal is None or n.symbol != s.symbol or n.calendar_id != cal.key
            or not _fresh(ref, now) or not _fresh(cal, now) or ref.observed_at != n.realtime_at
            or not n.allows(Family(t.family), now)):
        return None
    refs = (ref, cal)
    if t.family in {"long_straddle", "long_strangle"}:
        if t.long_vol_track == "cheap" and _between(
            t.worst_debit_fraction_of_spot, .0001, n.rv30 * math.sqrt(10 / 252),
        ):
            return "vol_cheap", refs, n.model
        return None
    thesis = s.thesis
    current = (thesis.view if thesis and thesis.active is True and thesis.thesis_id
               and _fresh(thesis.evidence, now) and thesis.view in {"bullish", "bearish"} else None)
    strong = current is not None and type(thesis.effective_conviction) is int and thesis.effective_conviction >= 8
    if current is not None:
        refs += (thesis.evidence,)
    trend = t.native_trend_vs_ma20
    if t.family == "put_credit_spread":
        aligned = current != "bearish" and (current == "bullish" or _finite(trend) and trend >= 0)
    elif t.family == "call_credit_spread":
        aligned = current != "bullish" and (current == "bearish" or _finite(trend) and trend <= 0)
    else:
        aligned = not strong and _between(trend, -.04, .04) and _between(t.abs_net_delta, 0, .12)
    return ("vol_rich", refs, n.model) if aligned else None


def _credit_event_cutoff(s: CandidateSnapshot, t: TemplateFacts, now: datetime) -> bool:
    return (t.family in {"put_credit_spread", "call_credit_spread"} and s.vol is not None
            and s.vol.ex_earnings_iv_pair is True and type(t.credit_earnings_date) is date
            and type(t.credit_earnings_sessions) is int and t.credit_earnings_sessions > 7
            and _time(t.credit_event_exit_at) and now < t.credit_event_exit_at
            and t.credit_event_exit_at.astimezone(_ET).date() < t.credit_earnings_date)


def _check(n: NominationLike, s: CandidateSnapshot, t: TemplateFacts, now: datetime) -> _Checked | None:
    if (not _fresh(t.evidence, now) or not all(x is True for x in (
            t.standard_tradable_contracts, t.quote_checks_passed, t.risk_book_fresh,
            t.economics_after_cost_passed, t.delta_agrees_with_research))
            or t.group_conflict is not False or t.stock_exit_working is not False):
        return None
    role, view = _TEMPLATE[t.family]
    if t.qualified_pending_stock_buy is not False and role != "hedge":
        return None
    if view in {"range", "long_vol"} and not _between(t.abs_net_delta, 0, .15):
        return None
    verified = _proof(s, t, now)
    if verified is None:
        return None
    kind, refs, trigger = verified
    predicates = ["policy_preview", "conflict_clear", "typed_authority"]
    cutoff = t.native_vol is None and kind == "vol_rich" and _credit_event_cutoff(s, t, now)
    if cutoff:
        predicates.append("ex_earnings_iv_pair")
    if n.source == "news" or n.source == "uw_flow" and kind != "equity_thesis":
        news = s.news
        if (not news or not _fresh(news.evidence, now) or not news.canonical_story_id
                or (n.source == "news" and n.story_id != news.canonical_story_id)
                or now - news.evidence.observed_at > timedelta(minutes=60)
                or news.materiality < 5 or news.same_issuer is not True or news.primary_or_corroborated is not True):
            return None
        refs += (news.evidence,)
        predicates.append("material_news")
    if n.source == "uw_flow":
        f = s.flow
        if (not f or f.symbol != s.symbol or n.key != f"uw_flow:{f.event_id}"
                or not _flow_ok(f, now)):
            return None
        # R4 keeps independent family authority. Source metadata lets the
        # downstream gate additionally enforce probation.
        refs += (EvidenceRef(f.event_id, f.observed_at, f.observed_at, f.observed_at + timedelta(minutes=5)),)
        if not _fresh(refs[-1], now):
            return None
        predicates.append("flow_plus_thesis" if kind == "equity_thesis" else "flow_plus_news")
    inputs = (t.edge_band, t.execution_quality, t.portfolio_fit, t.evidence_quality)
    if not all(_between(x, 0, 1) for x in inputs):
        return None
    score = sum(v * w for v, w in zip(inputs, (35, 25, 20, 15), strict=True))
    if t.family == "iron_condor" and s.vol and _fresh(s.vol.evidence, now):
        z = s.vol.underlier_flow_z
        if _between(z, -1, 1):
            score = min(95, score + 2 * (1 - abs(z)))
    # Same decision key across independent producers; no repeated model calls.
    raw = json.dumps((s.session.isoformat(), s.symbol, role, t.family, trigger), separators=(",", ":"))
    candidate_id = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    return _Checked(candidate_id, t.family, role, view, kind, (t.evidence, *refs), tuple(predicates), trigger, score,
                    t.credit_earnings_date if cutoff else None, t.credit_event_exit_at if cutoff else None)


def _strict_priority(packet: StrategistPacket, out: object) -> int | None:
    if type(out) is not dict or set(out) != {"candidate_id", "template_id", "verdict", "claim_ids", "veto", "priority"}:
        return None
    claims, priority = out["claim_ids"], out["priority"]
    if (out["candidate_id"] != packet.candidate_id or out["template_id"] != packet.template_id
            or out["verdict"] != "nominate" or out["veto"] != "none" or type(priority) is not int
            or not 0 <= priority <= 2 or type(claims) is not list or len(claims) != len(packet.claims)
            or not all(type(c) is str and len(c) <= 64 for c in claims) or set(claims) != set(packet.claims)):
        return None
    return priority


class OptionsFunnel:
    """Scheduler callback. Fresh trusted snapshot in, A's DeskIdea(s) out.

    The loader must assemble reconciled book/quote and normalized source data for
    the nomination. A/Risk revalidate execution, quantity and conflicts after
    handoff, and G owns durable queue/cadence. This module never touches a broker.
    """

    def __init__(
        self, *, enabled: bool = False, families: Iterable[str] = (),
        load: Callable[..., Awaitable[CandidateSnapshot | None]], clock: Callable[[], datetime],
        strategist: Strategist | None = None, budget: Budget | None = None,
        deterministic: Iterable[str] = ("equity_thesis",),
    ):
        self._enabled = enabled is True
        self._families = frozenset(families) & _TEMPLATE.keys()
        self._load, self._clock = load, clock
        self._strategist, self._budget = strategist, budget
        self._bypass = frozenset(deterministic) & {"equity_thesis", "protect_lot", "hedge_beta"}

    async def ideas(self, nomination: NominationLike, *, deadline: datetime) -> tuple[DeskIdea, ...]:
        if not self._enabled:
            return ()
        symbol = nomination.symbol
        source = _PERSISTED_SOURCE_ALIASES.get(nomination.source, nomination.source)
        if source not in _SOURCES or not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
            return ()
        if source != nomination.source:
            # G now emits canonical values, but claimed durable events can
            # still predate the change. Preserve their IDs and metadata.
            nomination = _NormalizedNomination(
                nomination.key, source, symbol, nomination.story_id, nomination.direction,
            )
        remaining = (deadline - self._clock()).total_seconds()
        if remaining <= 0:
            return ()
        try:
            async with asyncio.timeout(remaining):
                snapshot = await self._load(nomination, deadline=deadline)
        except TimeoutError:
            return ()
        if snapshot is None:
            return ()
        return await self._ideas(nomination, snapshot, deadline)

    async def _ideas(self, n: NominationLike, s: CandidateSnapshot, deadline: datetime) -> tuple[DeskIdea, ...]:
        now = self._clock()
        if (s.symbol != n.symbol or s.session != now.astimezone(_ET).date()
                or not _time(s.nominated_at) or not _time(s.expires_at) or not s.nominated_at <= now < s.expires_at
                or len(s.templates) > len(_TEMPLATE) or len({t.family for t in s.templates}) != len(s.templates)):
            return ()
        checked = [c for t in s.templates if t.family in self._families and (c := _check(n, s, t, now))]
        if not checked:
            return ()
        from stock_agent.options_families import Role, View
        from stock_agent.options_ideas import DeskIdea, EntryProof, IdeaSource, ProofKind, validate_proof

        checked.sort(key=lambda c: (-c.score, min(r.expires_at for r in c.evidence), c.candidate_id))
        ranked: list[DeskIdea] = []
        review_deadline = deadline - timedelta(milliseconds=100)
        for c in checked:
            remaining = (review_deadline - self._clock()).total_seconds()
            if c.score < 65 or remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    priority = await self._strategy(n, s, c, review_deadline)
            except TimeoutError:
                break
            now = self._clock()
            if priority is None or c.score + priority * 2.5 < 70 or any(not _fresh(r, now) for r in c.evidence):
                continue
            expiry = min(s.expires_at, *(r.expires_at for r in c.evidence))
            if now >= min(expiry, deadline):
                continue
            family = Family(c.family)
            meta = {}
            if c.kind == "event_vol":
                meta = {
                    "event_move": str(s.event.median_abs_move),
                    "event_move_asof": s.event.history_evidence.observed_at.isoformat(),
                    "event_implied_asof": s.event.implied_evidence.observed_at.isoformat(),
                    "event_move_expires_at": expiry.isoformat(),
                }
            native = next(t.native_vol for t in s.templates if t.family == c.family)
            if c.kind == "vol_cheap" and native is None:
                meta = cheap_forecast_meta(s.vol, expiry)
            if c.credit_earnings_date is not None and c.credit_event_exit_at is not None:
                meta |= {
                    "credit_earnings_date": c.credit_earnings_date.isoformat(),
                    "credit_event_exit_at": c.credit_event_exit_at.isoformat(),
                    "credit_ex_earnings_iv_pair": "true",
                }
            proof = EntryProof(
                kind=ProofKind(c.kind), version=1, underlying=s.symbol, view=View(c.view), families=(family,),
                predicates=MappingProxyType(dict.fromkeys(c.predicates, True)),
                evidence_ids=tuple(dict.fromkeys(r.key for r in c.evidence)),
                thesis_id=s.thesis.thesis_id if c.kind == "equity_thesis" else None,
                effective_conviction=s.thesis.effective_conviction if c.kind == "equity_thesis" else None,
                position_id=s.hedge.position_id if c.kind == "protect_lot" else None,
                event_at=s.event.event_at if c.kind == "event_vol" else None,
                asof=max(r.observed_at for r in c.evidence), expires_at=expiry,
                native_vol=native,
            )
            if validate_proof(proof, now) is None:
                ranked.append(DeskIdea(
                    idea_id=c.candidate_id, source=IdeaSource(n.source), underlying=s.symbol, role=Role(c.role),
                    proof=proof, score=c.score + priority * 2.5, nominated_at=s.nominated_at,
                    expires_at=expiry, story_id=n.story_id if n.source == "news" else None, family_hint=family,
                    meta=MappingProxyType(meta),
                ))
        # Same-symbol alternative templates compete before handoff. A stress-
        # reducing hedge stays eligible separately; A arbitrates against the book.
        now = self._clock()
        ranked = [i for i in ranked if now < i.expires_at]
        ranked.sort(key=lambda i: (-i.score, i.expires_at, i.idea_id))
        hedge = next((i for i in ranked if i.role == "hedge"), None)
        primary = next((i for i in ranked if i.role != "hedge"), None)
        return tuple(i for i in ranked if i is primary or i is hedge)

    async def _strategy(self, n: NominationLike, s: CandidateSnapshot, c: _Checked, deadline: datetime) -> int | None:
        # Only separately pre-authorized trusted authority bypasses the model.
        if c.kind in self._bypass and n.source != "uw_flow":
            return 0
        if self._strategist is None or self._budget is None:
            return None
        packet = StrategistPacket(
            c.candidate_id, c.family, c.kind, c.predicates,
            tuple(hashlib.sha256(r.key.encode()).hexdigest()[:24] for r in c.evidence), int(c.score // 5 * 5),
        )
        try:
            if not self._budget.reserve(c.candidate_id, s.session, self._strategist.max_cost_microusd, self._clock()):
                return None
            out = await self._strategist.choose(packet, max_input_tokens=6000, max_output_tokens=400, deadline=deadline)
        except Exception:
            # Model, budget, and transport failure are abstentions; never log payloads.
            return None
        return _strict_priority(packet, out)
