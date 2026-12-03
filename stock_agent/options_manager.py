"""Options manager: scan for entries, monitor and exit, reconcile, repair.

One instance, built by the scheduler with the shared services. Every broker
call goes through `stock_agent.broker.AlpacaClient` (raises on failure).

Mechanics this module guarantees:
- Spreads are one atomic multi-leg limit order (positive limit = debit), legs
  with `position_intent`; single options are simple limit orders.
- Fills are read back from the broker; entry debit and exit credit come from
  fills, never from the quote.
- The book is written before the order is sent (write-ahead with a
  deterministic client order id), so a crash cannot leave an invisible order.
- A failed request changes nothing; an unexplained broker difference marks the
  structure `unknown` and blocks new opens.
- Nothing is carried into expiry day: time exit at T-2 trading days; a bot
  started inside T-2 closes at the next session open + 5 minutes.
- Short stock found after an assignment is repaired by the execution engine's
  `cover_short` (one owner for covers); orphan short legs are bought back here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from dataclasses import replace as dc_replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent import options_live_hooks as live_hooks
from stock_agent.broker import BrokerError, BrokerOrder, BrokerPosition
from stock_agent.broker_factory import broker_name
from stock_agent.margin_capacity import ACCOUNT_MAX_AGE, MarginCapacity, MarginRegime
from stock_agent.options_book import (
    Leg,
    OptionsStateError,
    ReconcileReport,
    Structure,
    StructState,
    adopt_positions,
    evidence_by_symbol,
    leg_close_value,
    new_structure_id,
)
from stock_agent.options_policy import (
    MULTIPLIER,
    ContractQuote,
    Cooldown,
    Direction,
    ExitInputs,
    ExitReason,
    Proposal,
    estimate_trading_days,
    is_probable_session,
    mark_problem,
    Rejection,
    apply_result,
    breaks_thesis,
    build_proposal,
    exit_reason,
    fallback_close_limit,
    in_cooldown,
    parse_direction,
    parse_occ,
    candidate_expiries,
    quote_problem,
    size_structure,
)
from stock_agent.options_desk_engine import DeskEngineMixin, DeskHooks, DeskStressReadout
from stock_agent.options_exec import classify_error
from stock_agent.options_settings import OptionsSettings, load_options_settings
from stock_agent.options_structs import LegSpec, QuoteGrade, weakest
from stock_agent.risk_manager import OptionCommitment, RiskControls, TradeIntent, TradeKind

logger = logging.getLogger(__name__)
IBKR_DELAYED_QUOTE_LAG = timedelta(minutes=15)  # IBKR delayed (type 3) data: 15-20 min old
ET = ZoneInfo("America/New_York")

# estimated counts are trusted only this many sessions past the exit threshold
_FALLBACK_MARGIN = 5
_EXPIRY_DRIVEN = frozenset({ExitReason.TIME_EXIT, ExitReason.ADOPTED_EXPIRY, ExitReason.EX_DIVIDEND})
# Parsed locally, never sent as a server-side filter: Alpaca documents OPXRC
# but the live API rejects it ("422 invalid activity type: OPXRC"), and the
# live account reports exercise as OPEXC. Both spellings are kept for parsing.
OPTION_ACTIVITY_TYPES = ("FILL", "OPEXC", "OPXRC", "OPASN", "OPEXP", "OPTRD")
_FILLED = "filled"


def _activity_type(a: Any) -> str:
    t = a.get("activity_type") if isinstance(a, dict) else getattr(a, "activity_type", None)
    return str(t or "").upper()


_DEAD = {"canceled", "expired", "rejected", "done_for_day", "replaced", "suspended", "stopped"}


class OptionsError(RuntimeError):
    """An options action whose outcome is not known. Always loud."""


@dataclass(frozen=True)
class OptionCandidate:
    """A symbol handed to `scan` mid-session (news reactions, A5)."""

    symbol: str
    source: str = "news"
    story_id: str | None = None
    direction_hint: str | None = None  # bullish | bearish | BUY | BEARISH
    thesis_id: str | None = None  # owner ideas: the thesis the idea was built from
    owner_directive_added: str | None = None  # owner ideas: directive generation (ISO date)


@dataclass(frozen=True)
class CloseResult:
    filled: bool
    filled_qty: int
    avg_price: float | None
    order_id: str | None
    status: str
    reason: str = ""


@dataclass
class ScanOutcome:
    symbol: str
    opened: str | None = None  # structure id
    reason: str = ""
    # False when the answer may change soon (market or data gate, broker error, research
    # gate health); the caller should keep a news idea and offer it again later.
    final: bool = True
    story_id: str | None = None
    story_handled: bool = False  # the story id is durably recorded as handled
    # funnel stage at which a skipped symbol stopped (journal contract, options.scan_skip):
    # gate, capacity, underlying_quote, news, research, permission, chain, structure,
    # pricing, sizing, risk, owner, order, broker. Empty for an opened structure.
    stage: str = ""


SCAN_STAGES = ("gate", "capacity", "underlying_quote", "news", "research", "permission", "chain",
               "structure", "pricing", "sizing", "risk", "owner", "order", "broker")


def _never_sent(st: Structure) -> bool:
    """A reservation voided before any open order was sent: it neither answered nor sent
    anything for its story (master's rule: handled once final or an order was sent)."""
    return bool(st.open_never_sent and st.zero_fill_confirmed and st.st is StructState.VOID
                and not st.open_order_id)


_STALE_LEG = re.compile(r"(quote is \d+s old|quote has no timestamp)$")


def _stale_only(reason: str) -> bool:
    """True when every shape in a proposal rejection failed only on quote age."""
    parts = [p for p in (reason or "").split("; ") if p]
    return bool(parts) and all(_STALE_LEG.search(p.strip()) for p in parts)


def _gate_key(kind: str, text: str) -> str:
    """A stable id for a global blocker: digits, times and ids are masked so a counter or
    timestamp in the text doesn't make each scan look like a new state."""
    return f"{kind}:" + re.sub(r"[0-9a-f]{8,}|\d+", "#", str(text or "").lower()).strip()


def _gate_stage(reasons) -> str:
    """Stage for a research-gate refusal: a stale/missing news stamp is the earlier funnel
    stage ("news"); a refusal only for a stale quote is "underlying_quote"; else "research"."""
    text = reasons if isinstance(reasons, str) else ",".join(reasons or ())
    if "news_stale_or_unavailable" in text:
        return "news"
    codes = {x.strip() for x in text.split(",") if x.strip()}
    if codes == {"quote_stale_or_unavailable"}:
        return "underlying_quote"
    return "research"


def _owner_stage(problem: str) -> str:
    """Owner-lane problems: research-gate text classifies like the gate; the rest is owner."""
    return _gate_stage(problem) if problem.startswith("research gate") else "owner"


@dataclass
class MonitorOutcome:
    reconcile: ReconcileReport | None = None
    exits: list[tuple[str, str, str]] = field(default_factory=list)  # (structure id, reason, result)
    repairs: list[str] = field(default_factory=list)
    skipped: str = ""


async def _maybe(x: Any) -> Any:
    return await x if inspect.isawaitable(x) else x


def _drawdown_halts_options(controls: Any, config: Any = None) -> bool:
    """New option risk is refused whenever the drawdown throttle applies (paused or the
    rolling decision drawdown at/above the throttle), judged with the running config."""
    dd = getattr(controls, "drawdown", None)
    if dd is None:
        return False
    check = getattr(dd, "is_throttled", None)
    if callable(check):
        if config is None:
            from stock_agent.config import Config as config  # noqa: N813
        return bool(check(config))
    return bool(getattr(dd, "throttled", False))


def _f(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _parse_ts(x: Any) -> datetime | None:
    if not x:
        return None
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_CONTRACT_QUOTE_FIELDS = frozenset(f.name for f in dataclass_fields(ContractQuote))


def _cid(kind: str, structure_id: str, attempt: int = 0) -> str:
    h = hashlib.sha1(f"{structure_id}:{kind}:{attempt}".encode()).hexdigest()[:10]
    return f"sa-opt-{kind}-{structure_id[-12:]}-{attempt}-{h}"


class OptionsManager(DeskEngineMixin):
    def __init__(
        self,
        *,
        broker: Any,
        store: Any,
        gate: Any,
        risk: Any,
        snapshot: Callable[[], Any],
        calendar: Any,
        market_gate: Callable[[str], Awaitable[Any]],
        spot: Callable[[str], Any],
        cover_short: Callable[..., Awaitable[Any]] | None = None,
        universe: Callable[[], Iterable[str]] | None = None,
        risk_controls: Callable[[], RiskControls] | None = None,
        capital_lock: asyncio.Lock | None = None,
        defer_load: bool = False,
        ex_dividend: Callable[[str], Any] | None = None,
        journal: Any = None,
        alerts: Any = None,
        config: Any = None,
        settings: OptionsSettings | None = None,
        now: Callable[[], datetime] | None = None,
        desk: DeskHooks | None = None,
        research_refresh: Callable[[str, datetime], Any] | None = None,
    ) -> None:
        self.broker = broker
        # ResearchSources.refresh_entry_inputs(symbol, now): re-reads a stale quote/news proof
        # before an owner re-verify (a no-op while fresh); same hook ExecutionEngine uses
        self._research_refresh = research_refresh
        self.store = store
        self.gate = gate
        self.risk = risk
        self._snapshot = snapshot
        self.calendar = calendar
        self._market_gate = market_gate
        self._spot = spot
        self._cover_short = cover_short
        self._universe = universe or (lambda: ())
        self._risk_controls = risk_controls or (lambda: RiskControls())
        self._bad_marks: set[str] = set()
        self._spot_at: dict[str, datetime] = {}  # actual time of the last accepted underlying quote
        self._capital_lock = capital_lock
        self._closed_queue: list[str] = []
        self._ex_dividend = ex_dividend
        self.journal = journal
        self.alerts = alerts
        self.settings = settings or load_options_settings(config)
        self._config = config
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = asyncio.Lock()
        self._stale_refreshed: dict[str, datetime] = {}  # symbol -> last stale-input refresh
        self._scan_refresh_left = 0.0  # seconds of stale-input refresh left in this scan
        self._last_gate_key: str | None = None  # last global blocker journalled (state changes only)
        self._expiry_tries: dict[str, int] = {}  # expiry-pricing calls per symbol in this scan
        self.structures: list[Structure] = []
        self.cooldowns: dict[str, Cooldown] = {}
        self.meta: dict[str, Any] = {}
        self.load_error: str | None = None
        self._loaded = False
        self._desk = desk  # V2 desk seams; inert unless OPTIONS_ENGINE_V2 and OPTIONS_DESK_ENABLED
        self.last_desk_stress: DeskStressReadout | None = None
        if not defer_load:
            self.load_state()

    # ---------------------------------------------------------------- state
    def load_state(self) -> None:
        """Read the book (call after the shared store is opened when built with
        defer_load=True). Every public entry point also loads lazily."""
        self._load()
        self._loaded = True

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        try:
            self.load_state()
        except OptionsStateError:
            raise
        except Exception as e:  # store not open yet: fail loudly, never report "nothing committed"
            raise OptionsError(f"options book not loaded: {e}") from e

    def _load(self) -> None:
        try:
            self.structures, self.cooldowns, self.meta = self.store.load()
        except OptionsStateError as e:
            # rebuilt from the broker at the next reconcile (adoption); opens blocked until then
            self.load_error = str(e)
            self.structures, self.cooldowns, self.meta = [], {}, {"rebuild": True}
            logger.error("%s", e)

    def _save(self) -> None:
        self.store.save(self.structures, self.cooldowns, self.meta)

    @property
    def mode(self):
        return self.settings.mode

    def live(self) -> list[Structure]:
        return [s for s in self.structures if s.st.live]

    def get(self, structure_id: str) -> Structure | None:
        return next((s for s in self.structures if s.id == structure_id), None)

    @contextlib.asynccontextmanager
    async def _capital_lock_cm(self):
        if self._capital_lock is None:
            yield
        else:
            async with self._capital_lock:
                yield

    def risk_commitments(self) -> tuple[OptionCommitment, ...]:
        """Public alias for the equity lane's projection: every open and pending structure."""
        return self.commitments()

    def commitments(self) -> tuple[OptionCommitment, ...]:
        """Open and pending structures for risk: max loss for all; for pending ones the
        debit is also reserved as cash (identified by order ids) until the fill shows
        up in the broker's cash. Raises OptionsError if the book can't be loaded."""
        self._ensure_loaded()
        out = []
        for s in self.live():
            ml = s.max_loss if s.max_loss is not None else 0.0
            ids = tuple(i for i in (s.open_order_id, s.open_client_id) if i) if s.st is StructState.PENDING else ()
            cash = Decimal(str(round(ml, 2))) if s.st is StructState.PENDING else Decimal(0)
            kw: dict[str, Any] = {}
            if ids:
                kw["order_ids"] = ids
            if s.reservation is not None and s.st is StructState.PENDING:  # V2: B's reserved dimensions
                cash = Decimal(str(round(s.reservation.get("cash", 0.0), 2)))
                kw["options_bp_reserved"] = Decimal(str(round(s.reservation.get("options_bp", 0.0), 2)))
                kw["maintenance_reserved"] = Decimal(str(round(s.reservation.get("maintenance", 0.0), 2)))
            try:
                out.append(OptionCommitment(s.id, Decimal(str(round(ml, 2))), cash, **kw))
            except TypeError:  # older risk interface without order_ids
                out.append(OptionCommitment(s.id, Decimal(str(round(ml, 2))), cash))
        return tuple(out)

    def open_max_loss(self) -> float:
        return round(sum(s.max_loss or 0.0 for s in self.live()), 2)

    def open_blocker(self) -> str | None:
        """Why no new structure may open right now, or None."""
        if not self._loaded:
            return "options book not loaded"
        if not self.mode.may_open:
            return f"OPTIONS_MODE={self.mode.value}"
        if self.load_error or self.meta.get("rebuild"):
            return "options book is being rebuilt from the broker"
        # A structure in repair/unknown only blocks its own underlying (it is live) unless its
        # risk is uncapped: then nothing new opens until the repair or the evidence clears it.
        bad = [s for s in self.structures if s.st in (StructState.UNKNOWN, StructState.REPAIR) and s.max_loss is None]
        if bad:
            return (f"{len(bad)} structure(s) with uncapped risk need attention "
                    f"({', '.join(sorted({f'{s.underlying} {s.st.value}' for s in bad}))}); "
                    "clears when the repair order fills or broker activity explains the legs")
        return None

    # -------------------------------------------------------------- pre-open reconcile
    async def reconcile_before_open(self, underlying: str, *, now: datetime | None = None) -> str | None:
        """Fresh broker check right before an open, under the manager lock.

        Returns a veto string, or None when the broker agrees with the book.
        Callers that already hold the manager lock use
        `_reconcile_before_open_locked` (asyncio locks are not re-entrant)."""
        async with self._lock:
            return await self._reconcile_before_open_locked(underlying, now=now)

    async def _reconcile_before_open_locked(self, underlying: str, *, now: datetime | None = None) -> str | None:
        """Read positions, open orders and the stock book now (no cached snapshot) and veto when:

        * any option position differs from what the book expects, on any underlying
          (an unknown short anywhere is uncapped risk, the same rule `open_blocker`
          applies after a reconcile), allowing a pending open its partial fill;
        * any working option order is not one of the book's own working orders;
        * the stock position on `underlying` differs from the stock book.

        Read-only: the book is not changed (the next reconcile adopts or repairs).
        Any read failure vetoes (fail closed)."""
        sym = underlying.upper()
        now = now or self._now()
        try:
            positions = await self.broker.get_positions()
            orders = await self.broker.list_orders("open", nested=True)
            snap = await _maybe(self._snapshot())
        except Exception as e:  # noqa: BLE001 - any failure must veto the open
            why = f"pre-open check failed closed: could not read the broker ({type(e).__name__})"
            self._j("options.preopen_veto", underlying=sym, reason=why, at=now.isoformat())
            return why
        problems: list[str] = []
        held = (StructState.OPEN, StructState.CLOSING, StructState.UNKNOWN, StructState.REPAIR)
        expected: dict[str, int] = {}
        pending: dict[str, int] = {}
        for st in self.structures:
            target = expected if st.st in held else pending if st.st is StructState.PENDING else None
            if target is None:
                continue
            for leg_sym, q in st.expected_positions().items():
                target[leg_sym] = target.get(leg_sym, 0) + q
        broker_opt = {p.symbol: int(round(p.qty)) for p in positions if p.is_option}
        for leg_sym in sorted(set(expected) | set(broker_opt)):
            e, b = expected.get(leg_sym, 0), broker_opt.get(leg_sym, 0)
            if b == e:
                continue
            extra, room = b - e, pending.get(leg_sym, 0)
            if room and (extra > 0) == (room > 0) and abs(extra) <= abs(room):
                continue  # an open still in flight may have (partly) filled
            problems.append(f"{leg_sym}: book {e}, broker {b}")
        known_cids: set[str] = set()
        known_prefixes = ["sa-opt-bsc-"]  # orphan-short buy-backs from the repair lane
        for st in self.structures:
            if st.st is StructState.PENDING and st.open_client_id:
                known_cids.add(st.open_client_id)
                known_prefixes.append(f"sa-opt-open-{st.id[-12:]}-")
            if st.st in (StructState.CLOSING, StructState.REPAIR, StructState.OPEN) and st.close_client_id:
                known_cids.add(st.close_client_id)
            if st.st in (StructState.CLOSING, StructState.REPAIR):
                known_prefixes.append(f"sa-opt-close-{st.id[-12:]}-")
        for o in orders:
            syms = [o.symbol] if o.symbol else []
            syms += [lg.symbol for lg in o.legs if lg.symbol]
            if not (o.order_class == "mleg" or o.asset_class == "us_option" or any(parse_occ(x) for x in syms)):
                continue
            cid = o.client_order_id or ""
            if cid in known_cids or any(cid.startswith(px) for px in known_prefixes):
                continue
            problems.append(f"working option order {o.id} ({', '.join(syms) or 'no symbol'}) not in the book")
        holding = getattr(snap, "holding", None)
        if callable(holding):
            try:
                h = holding(sym)
                book_qty = Decimal(str(getattr(h, "qty", 0) or 0)) if h is not None else Decimal(0)
            except Exception as e:  # noqa: BLE001
                problems.append(f"stock book for {sym} unreadable ({type(e).__name__})")
            else:
                broker_qty = sum((Decimal(str(p.qty)) for p in positions if p.is_equity and p.symbol == sym),
                                 Decimal(0))
                if broker_qty != book_qty:
                    problems.append(f"{sym} shares: book {book_qty:f}, broker {broker_qty:f}")
        if not problems:
            return None
        why = "pre-open reconcile: " + "; ".join(problems[:3]) + (
            f" (+{len(problems) - 3} more)" if len(problems) > 3 else "")
        self._j("options.preopen_veto", underlying=sym, reason=why, at=now.isoformat())
        return why

    # -------------------------------------------------------------- helpers
    def _j(self, kind: str, **fields: Any) -> None:
        if self.journal is None:
            return
        try:
            self.journal.append(kind, **fields)
        except Exception:  # journal never blocks trading
            logger.exception("journal append failed for %s", kind)

    async def _notify(self, method: str, **kw: Any) -> bool:
        """Use AlertService's typed hook when it has one. True if delivered."""
        fn = getattr(self.alerts, method, None) if self.alerts is not None else None
        if fn is None:
            return False
        try:
            await _maybe(fn(**kw))
            return True
        except Exception:
            logger.exception("alert hook %s failed", method)
            return False

    def _legs_summary(self, st: Structure) -> str:
        return " / ".join(f"{'+' if lg.side == 'buy' else '-'}{lg.ratio} {lg.type} {lg.strike:g}" for lg in st.legs) \
            + f" exp {st.expiry}"

    async def _rejected(self, st_or_symbol: Any, side: str, qty: int, reason: str, title: str, key: str) -> None:
        sym = st_or_symbol if isinstance(st_or_symbol, str) else st_or_symbol.underlying
        fn = getattr(self.alerts, "alert_order_rejected", None) if self.alerts is not None else None
        kw: dict[str, Any] = {"symbol": sym, "side": side, "qty": qty, "reason": reason}
        try:  # older AlertService hooks take no asset_class
            if fn is not None and "asset_class" in inspect.signature(fn).parameters:
                kw["asset_class"] = "option"
        except (TypeError, ValueError):
            pass
        if not await self._notify("alert_order_rejected", **kw):
            await self._alert("critical", title, reason, key=key)

    async def _flush_closed(self, now: datetime) -> None:
        while self._closed_queue:
            st = self.get(self._closed_queue.pop(0))
            if st is not None:
                await self._closed_alert(st, now)

    async def _closed_alert(self, st: Structure, now: datetime) -> None:
        held = (now - (_parse_ts(st.opened_at) or now)).days if st.opened_at else None
        ledger = getattr(self.store, "ledger", None)
        is_desk = (
            self.is_v2(st)
            or self._desk_on()
            or st.family is not None
            or st.certified_max_loss is not None
            or ledger is not None
        )
        if not is_desk:
            await self._notify(
                "send_option_structure_closed",
                underlying=st.underlying,
                strategy=st.strategy,
                legs_summary=self._legs_summary(st),
                realized_pnl=st.realized_pnl,
                exit_reason=st.exit_reason or "",
                held_days=held,
            )
            return

        pnl_live_equiv: float | None = None
        unscorable_reason: str | None = None
        if ledger is not None:
            try:
                rows = [r for r in ledger.closed_rows() if r.get("structure_id") == st.id]
                if rows:
                    raw_le = rows[-1].get("pnl_live_equiv_usd")
                    pnl_live_equiv = float(raw_le) if raw_le is not None else None
                    unscorable_reason = rows[-1].get("live_equiv_reason")
            except Exception:
                logger.exception("failed reading ledger close score for %s", st.id)
        if pnl_live_equiv is None and not unscorable_reason:
            unscorable_reason = (
                "exercise_or_assignment"
                if st.exit_reason in {"delivered", "assigned", "exercised"}
                else ("missing_fill_prices" if st.realized_pnl is None else "ledger_disabled")
            )
        close_grade = (st.order_grades.get(st.close_client_id or "") if st.close_client_id else None) or st.quote_grade
        if st.quote_grade and close_grade and st.quote_grade != close_grade:
            try:
                close_grade = weakest([QuoteGrade(st.quote_grade), QuoteGrade(close_grade)]).value
            except ValueError:
                pass
        max_loss = st.certified_max_loss if st.certified_max_loss is not None else st.max_loss
        entry_ps = st.net_open_ps if st.net_open_ps is not None else st.entry_debit
        await self._notify(
            "send_option_structure_closed",
            underlying=st.underlying,
            strategy=st.strategy,
            family=st.family or st.strategy,
            structure_id=st.id,
            legs_summary=self._legs_summary(st),
            realized_pnl=st.realized_pnl,
            pnl_live_equiv=pnl_live_equiv,
            unscorable_reason=unscorable_reason,
            max_loss=max_loss,
            exit_reason=st.exit_reason or "",
            held_days=held,
            entry_net_ps=entry_ps,
            exit_net_ps=st.exit_credit,
            quote_grade=close_grade,
            earnings_date=st.earnings_date,
            earnings_cutoff_at=st.earnings_cutoff_at,
            emit_breach_alert=False,
            session_date=self._today(now),
        )

    async def _alert(self, severity: str, title: str, body: str, key: str | None = None) -> None:
        logger.log({"critical": logging.ERROR, "error": logging.ERROR, "warning": logging.WARNING}.get(severity, logging.INFO), "%s: %s", title, body)
        if self.alerts is None:
            return
        try:
            fn = getattr(self.alerts, "alert", self.alerts)
            await _maybe(fn(severity, title, body, key=key))
        except Exception:
            logger.exception("alert failed: %s", title)

    async def _gate(self, purpose: str) -> tuple[bool, str]:
        try:
            d = await _maybe(self._market_gate(purpose))
        except Exception as e:  # fail closed
            return False, f"market gate failed: {e}"
        if isinstance(d, bool):
            return d, ""
        return bool(getattr(d, "allowed", getattr(d, "ok", False))), str(getattr(d, "reason", ""))

    def _today(self, now: datetime) -> date:
        return now.astimezone(ET).date()

    def _calendar_days(self, a: date, b: date) -> int | None:
        """Broker-calendar count only; new entries never use an estimate."""
        try:
            return self.calendar.trading_days_between(a, b)
        except Exception:
            return None

    def _trading_days(self, a: date, b: date) -> int | None:
        """For managing held structures: falls back to an estimate for distant dates so a
        calendar outage does not force-close them; near expiry unknown stays None (close)."""
        n = self._calendar_days(a, b)
        if n is not None or b < a:
            return n
        # Beyond the broker calendar's window: use the weekday/holiday estimate, but only
        # for clearly distant dates. Near expiry an unknown count stays None (close).
        est = estimate_trading_days(a, b)
        if est is not None and est > self.settings.exit_trading_days_before_expiry + _FALLBACK_MARGIN:
            return est
        return None

    def _add_trading_days(self, d: date, n: int) -> date:
        cur = d
        for _ in range(n):
            nxt = None
            try:
                nxt = self.calendar.next_session(cur)
            except Exception:
                nxt = None
            if nxt is None:
                # calendar not covered that far: weekdays minus rule-based NYSE holidays
                cur = cur + timedelta(days=1)
                while not is_probable_session(cur):
                    cur += timedelta(days=1)
            else:
                cur = getattr(nxt, "date", None) or getattr(nxt, "day")
        return cur

    def _next_session_date(self, d: date) -> date | None:
        try:
            nxt = self.calendar.next_session(d)
        except Exception:
            return None
        return None if nxt is None else (getattr(nxt, "date", None) or getattr(nxt, "day", None))

    async def _spot_now(self, symbol: str, now: datetime) -> tuple[float | None, str]:
        try:
            r = await _maybe(self._spot(symbol))
        except Exception as e:
            return None, f"quote failed: {e}"
        if r is None:
            return None, "no quote"
        if isinstance(r, tuple):
            px, at = r
        else:
            actual = getattr(r, "symbol", None)
            if isinstance(actual, str) and actual and actual.upper() != symbol.upper():
                # the market-data layer resolved a rename: never trade options on a stale symbol
                return None, f"symbol now trades as {actual}"
            px, at = getattr(r, "price", None), getattr(r, "at", None) or getattr(r, "as_of", None)
        px = _f(px)
        at = _parse_ts(at) if not isinstance(at, datetime) else at
        if px is None or px <= 0:
            return None, "no quote"
        if at is None or (now - at).total_seconds() > self.settings.max_quote_age_s:
            return None, "stale quote"
        self._spot_at[symbol.upper()] = at
        return px, ""

    async def _quotes(self, symbols: Sequence[str], contracts: dict[str, dict] | None = None) -> dict[str, ContractQuote]:
        hooks = self._desk if self._desk_on() else None
        choose_feed = hooks.alpaca_option_feed if hooks is not None else None
        feed = choose_feed() if choose_feed is not None else None
        if feed is None:
            snaps = await self.broker.get_option_snapshots(list(symbols))
        else:
            try:
                snaps = await self.broker.get_option_snapshots(list(symbols), feed=feed)
            except BrokerError as exc:
                if feed != "opra" or exc.status not in {401, 403}:
                    raise
                # Discard the entire failed request, including any earlier successful chunks.
                if hooks is not None and hooks.alpaca_opra_denied is not None:
                    hooks.alpaca_opra_denied()
                feed = "indicative"
                snaps = await self.broker.get_option_snapshots(list(symbols), feed=feed)
        grade = ("realtime" if feed == "opra" else "indicative" if feed is not None or hooks is None
                 else hooks.option_feed_grade)
        out: dict[str, ContractQuote] = {}
        for sym in symbols:
            occ = parse_occ(sym)
            snap = snaps.get(sym)
            if occ is None or not snap:
                continue
            q = snap.get("latestQuote") or {}
            g = snap.get("greeks") or {}
            c = (contracts or {}).get(sym) or {}
            meta = snap.get("ibkr_meta")
            if isinstance(meta, Mapping):
                bid_at = _parse_ts(meta.get("bid_gateway_observed_at"))
                ask_at = _parse_ts(meta.get("ask_gateway_observed_at"))
                und_at = _parse_ts(meta.get("underlying_gateway_observed_at"))
                greeks_at = _parse_ts(meta.get("greeks_gateway_observed_at"))
                raw_mdt = meta.get("market_data_type")
                mdt = int(raw_mdt) if isinstance(raw_mdt, int) and not isinstance(raw_mdt, bool) else None
                cleared = bool(meta.get("initial_cache_cleared", False))
                if mdt == 1 and cleared and bid_at is not None and ask_at is not None:
                    quote_at = min(bid_at, ask_at)
                elif mdt == 3:
                    # Delayed data is 15-20 min behind the market, and its clock is the gateway's
                    # receipt time. Date it back by the minimum delay so it can never pass the
                    # quote-age gate (max_quote_age_s, 120 s) as if it were live.
                    t = _parse_ts(q.get("t"))
                    quote_at = t - IBKR_DELAYED_QUOTE_LAG if t is not None else None
                else:  # frozen (2), delayed-frozen (4), unverified live: no quote time
                    quote_at = None
                oi = c.get("open_interest")
                if oi in (None, ""):
                    oi = meta.get("open_interest", snap.get("open_interest"))
                vol = meta.get("volume", snap.get("volume"))
                q_grade = str(meta.get("grade") or QuoteGrade.UNAVAILABLE.value)
                q_source = str(meta.get("source") or "ibkr_opra")
                g_source = meta.get("greeks_source")
                extra = {
                    "volume": int(float(vol)) if vol not in (None, "") else None,
                    "quote_clock_source": str(meta.get("quote_clock_source") or "ibkr_gateway"),
                    "market_data_type": mdt,
                    "connection_epoch": meta.get("connection_epoch"),
                    "subscription_epoch": meta.get("subscription_epoch"),
                    "initial_cache_cleared": cleared,
                    "exchange_observed_at": None,
                    "bid_gateway_observed_at": bid_at,
                    "ask_gateway_observed_at": ask_at,
                    "underlying_gateway_observed_at": und_at,
                    "greeks_gateway_observed_at": greeks_at,
                    "gamma": _f(meta.get("gamma", g.get("gamma"))),
                    "theta": _f(meta.get("theta", g.get("theta"))),
                    "vega": _f(meta.get("vega", g.get("vega"))),
                    "xsp_settlement_verified": bool(
                        meta.get("xsp_settlement_verified", snap.get("xsp_settlement_verified", False)),
                    ),
                    "xsp_settlement_reason": meta.get(
                        "xsp_settlement_reason", snap.get("xsp_settlement_reason"),
                    ),
                }
                ctor_extra = {k: v for k, v in extra.items() if k in _CONTRACT_QUOTE_FIELDS}
                cq = ContractQuote(
                    sym, occ.underlying, occ.expiry, occ.type, occ.strike,
                    _f(q.get("bp")), _f(q.get("ap")), quote_at,
                    int(float(oi)) if oi not in (None, "") else None,
                    _f(g.get("delta")), _f(snap.get("impliedVolatility")),
                    grade=q_grade, source=q_source,
                    greeks_source=str(g_source) if g_source else None,
                    **ctor_extra,
                )
                for k, v in extra.items():
                    if k not in _CONTRACT_QUOTE_FIELDS:
                        object.__setattr__(cq, k, v)
                out[sym] = cq
                continue
            oi = c.get("open_interest")
            out[sym] = ContractQuote(
                sym, occ.underlying, occ.expiry, occ.type, occ.strike,
                _f(q.get("bp")), _f(q.get("ap")), _parse_ts(q.get("t")),
                int(float(oi)) if oi not in (None, "") else None,
                _f(g.get("delta")), _f(snap.get("impliedVolatility")),
                grade=grade, source=f"alpaca_{feed}" if feed is not None else "alpaca",
                greeks_source="alpaca" if hooks is not None and _f(g.get("delta")) is not None else None,
            )
        return out

    # ===================================================================== scan
    async def scan(self, now: datetime | None = None,
                   candidates: Sequence[OptionCandidate] | None = None) -> list[ScanOutcome]:
        """Look for entries. With `candidates` only those symbols are tried
        (news reactions); otherwise the research universe."""
        now = now or self._now()
        async with self._lock:
            self._ensure_loaded()
            blocker = self.open_blocker()
            if blocker:
                self._gate_skip(_gate_key("open_blocker", blocker), blocker)
                syms = [c.symbol for c in candidates] if candidates else []
                return [ScanOutcome(s, None, blocker, final=False, stage="gate") for s in syms] or [ScanOutcome("*", None, blocker, final=False, stage="gate")]
            try:
                await self._reconcile_locked(now)
            except BrokerError as e:
                self._gate_skip(f"reconcile_failed:{e.kind}", f"reconcile failed: {e}")
                return [ScanOutcome("*", None, f"reconcile failed: {e}", final=False, stage="gate")]
            blocker = self.open_blocker()
            if blocker:
                self._gate_skip(_gate_key("open_blocker", blocker), blocker)
                return [ScanOutcome("*", None, blocker, final=False, stage="gate")]
            ok, why = await self._gate("entry")
            if not ok:
                self._gate_skip(_gate_key("market_gate", why), f"market gate: {why}")
                return [ScanOutcome("*", None, f"market gate: {why}", final=False, stage="gate")]
            self._last_gate_key = None  # past the global gates: the next blocker is a change
            self._expiry_tries = {}  # expiry-pricing calls per symbol in this scan
            if candidates is None:
                cands = [OptionCandidate(s, source="scan") for s in dict.fromkeys(self._universe())]
            else:
                cands = list(candidates)
            out = []
            self._scan_refresh_left = self._STALE_REFRESH_BUDGET_S
            for c in cands:
                err: BrokerError | None = None
                try:
                    o = await self._try_open(c, now)
                except BrokerError as e:
                    err = e
                    o = ScanOutcome(c.symbol, None, f"broker: {e}", final=False, stage="broker")
                if c.story_id:
                    o.story_id = c.story_id
                    if o.final or o.opened:
                        self._mark_story(c.story_id)
                    o.story_handled = self.is_story_handled(c.story_id)
                out.append(o)
                if err is not None:
                    if err.uncertain:
                        await self._alert("critical", "Options order outcome unknown", f"{c.symbol}: {err}",
                                          key=f"opt-uncertain-{c.symbol}")
                        break
                    if err.kind in ("auth", "network", "timeout", "server"):
                        break
            for o in out:
                if not o.opened:
                    self._j("options.scan_skip", symbol=o.symbol, reason=o.reason, stage=o.stage)
            return out

    def _gate_skip(self, key: str, reason: str) -> None:
        """Journal a global blocker once per state change (by a stable blocker id, so a
        varying error text doesn't write an event every scan); the reason keeps the detail."""
        if key != self._last_gate_key:
            self._last_gate_key = key
            self._j("options.scan_skip", symbol="*", reason=reason, stage="gate")

    def is_story_handled(self, story_id: str) -> bool:
        """True once a news story has had a final answer or an order was sent for it.
        Persisted in the book, so replays after a crash are answered the same way."""
        return story_id in set(self.meta.get("stories", [])) or any(
            x.story_id == story_id and not _never_sent(x) for x in self.structures)

    def handled_story_ids(self, story_ids: Iterable[str]) -> set[str]:
        return {sid for sid in story_ids if sid and self.is_story_handled(sid)}

    def _mark_story(self, story_id: str) -> None:
        if story_id in set(self.meta.get("stories", [])):
            return
        self.meta["stories"] = (list(self.meta.get("stories", [])) + [story_id])[-500:]
        self._save()

    def _news_opens_today(self, today: date) -> int:
        return sum(1 for s in self.structures
                   if s.source == "news" and s.opened_at and s.opened_at[:10] == today.isoformat()
                   and s.st is not StructState.VOID)

    # ---------------------------------------------------------- owner-backed
    def _owner_ledger(self) -> Any:
        return getattr(self.gate, "ledger", None)

    def _owner_structures(self, sym: str, added: str) -> list[Structure]:
        return [x for x in self.structures
                if x.source == "owner" and x.underlying == sym and x.owner_directive_added == added]

    def _owner_book_used(self, sym: str, added: str) -> bool:
        """An owner structure for this directive generation uses it up: pending (outcome
        unknown), open, partial, closed, stopped, expired, or voided without a broker-confirmed
        zero fill; none of them re-arms. Only a confirmed zero fill frees the shot (lead ruling 2)."""
        return any(not (x.st is StructState.VOID and x.zero_fill_confirmed)
                   for x in self._owner_structures(sym, added))

    def _owner_release(self, x: Structure) -> bool:
        """Hand back the durable claim of one saved, broker-confirmed zero-fill owner structure.
        Without the ledger method (or on any error) the shot stays spent (fail closed)."""
        if not (x.source == "owner" and x.owner_directive_added and x.st is StructState.VOID
                and x.zero_fill_confirmed and not x.owner_claim_released):
            return False
        release = getattr(self._owner_ledger(), "release_owner_option", None)
        if release is None:
            return False
        try:
            if release(x.underlying, date.fromisoformat(x.owner_directive_added), x.id) is not True:
                return False
        except Exception as e:
            logger.warning("owner claim release failed for %s: %s", x.id, type(e).__name__)
            return False
        x.owner_claim_released = True
        x.note("owner option claim released: confirmed zero fill")
        self._j("options.owner_claim_released", structure_id=x.id, underlying=x.underlying,
                owner_directive_added=x.owner_directive_added)
        self._save()
        return True

    def _owner_release_voided(self, sym: str) -> None:
        """Backstop before the gate is asked (the gate denies while the claim stands): release
        any saved confirmed zero fill a crash left unreleased."""
        for x in self.structures:
            if x.source == "owner" and x.underlying == sym:
                self._owner_release(x)

    async def _owner_settle(self, st: Structure) -> None:
        """Eagerly, when an owner open ends VOID: a confirmed zero fill frees the shot now; a
        void the broker never confirmed keeps it spent and tells the owner once (F2)."""
        if st.source != "owner" or st.st is not StructState.VOID or not st.owner_directive_added:
            return
        if st.zero_fill_confirmed:
            self._owner_release(st)
        else:
            await self._owner_spent_alert(st.underlying, st.owner_directive_added)

    async def _owner_proof(self, c: OptionCandidate, sym: str, now: datetime) -> tuple[Any, Any, str | None]:
        """(eligibility, proof, problem). The proof is the typed OwnerEntryProof the research
        gate issues after re-reading the focus file and the current thesis; idea metadata is
        only cross-checked against it, never trusted on its own."""
        self._owner_release_voided(sym)
        await self._owner_refresh(sym)
        try:
            el = await _maybe(self.gate.is_entry_eligible(sym, now, allow_owner=True, owner_lane="option"))
        except TypeError:
            return None, None, "research gate has no owner option lane"
        if not el.ok:
            await self._owner_orphan_check(sym, c.owner_directive_added)
            return el, None, "research gate: " + ",".join(el.reasons)
        proof = getattr(el, "owner_entry", None)
        if proof is None:
            return el, None, "owner directive: no proof from the research gate"
        added = proof.added.isoformat()
        if (proof.symbol.upper() != sym or proof.thesis_id != el.thesis_id
                or getattr(proof, "lane", "option") != "option"
                or (c.thesis_id is not None and c.thesis_id != proof.thesis_id)
                or (c.owner_directive_added is not None and c.owner_directive_added != added)):
            return el, None, "owner directive: idea does not match the current directive or thesis"
        # the gate returns BUY, or HOLD for an owner option-only held thesis whose current
        # held review is unchanged/strengthened; the proof is what makes either actionable
        raw_dir = str(getattr(el.direction, "value", el.direction) or "").upper()
        if parse_direction(el.direction) is not Direction.BULLISH and raw_dir != "HOLD":
            return el, None, "owner directive: only a bullish structure is allowed"
        if c.direction_hint and parse_direction(c.direction_hint) is not Direction.BULLISH:
            return el, None, "owner directive: only a bullish structure is allowed"
        if self._owner_book_used(sym, added):
            if any(x.st is StructState.VOID and not x.zero_fill_confirmed
                   for x in self._owner_structures(sym, added)):
                await self._owner_spent_alert(sym, added)
            return el, None, "owner directive already used for an option structure"
        ledger = self._owner_ledger()
        used = getattr(ledger, "owner_directive_used", None)
        try:
            spent = used is None or used(sym, proof.added, lane="option") is not False
        except Exception as e:  # unreadable claim state -> no entry
            return el, None, f"owner directive state unavailable: {e}"
        if spent:
            await self._owner_orphan_check(sym, added)
            return el, None, "owner directive already used or vetoed"
        return el, proof, None

    async def _owner_orphan_check(self, sym: str, added: str | None) -> None:
        """Independently of the gate verdict: a ledger claim for this generation with no
        resolved structure in the book (or only an unconfirmed void) is an orphan; alert once."""
        if not added:
            return
        ledger = self._owner_ledger()
        used = getattr(ledger, "owner_directive_used", None)
        vetoed = getattr(ledger, "owner_directive_vetoed", None)
        try:
            d = date.fromisoformat(added)
            if used is None or used(sym, d, lane="option") is not True:
                return
            if vetoed is not None and vetoed(sym, d):
                return
        except Exception:
            return
        mine = self._owner_structures(sym, added)
        if not mine or all(x.st is StructState.VOID and not x.zero_fill_confirmed for x in mine):
            await self._owner_spent_alert(sym, added)

    async def _owner_spent_alert(self, sym: str, added: str) -> None:
        """Claimed but not provably resolved (crash between claim and reservation, or a void
        the broker never confirmed): the shot stays spent; tell the owner once (durably)."""
        key = f"opt-owner-spent-{sym}-{added}"
        seen = self.meta.setdefault("owner_spent_alerted", [])
        if key in seen:
            return
        seen.append(key)
        self._save()
        await self._alert("critical", f"Owner option idea spent: {sym}",
                          f"Directive added {added} has a claimed option shot with no confirmed outcome. "
                          "It stays spent; change 'added' in the focus file to re-arm on purpose.", key=key)

    def _owner_claim(self, sym: str, proof: Any, structure_id: str) -> bool:
        """Durable one-shot claim (ledger CAS); idempotent for the same structure id."""
        claim = getattr(self._owner_ledger(), "claim_owner_option", None)
        if claim is None:
            return False
        try:
            return claim(sym, proof.added, structure_id) is True
        except Exception:
            return False

    _REFRESHABLE = frozenset({"quote_stale_or_unavailable", "news_stale_or_unavailable"})
    # The stale-input refresh runs under the scan lock that exit monitoring also takes: bound it
    # by one aggregate time budget per scan (not per candidate) and once per symbol per news
    # TTL across scans (success or failure), so a slow poll cannot stall exit monitoring.
    _STALE_REFRESH_BUDGET_S = 3.0
    _MAX_EXPIRY_TRIES = 3  # expiries priced per symbol per scan (bounds snapshot calls)
    _STALE_REFRESH_COOLDOWN = timedelta(minutes=20)

    def _may_stale_refresh(self, sym: str, now: datetime) -> bool:
        if self._research_refresh is None or self._scan_refresh_left <= 0.05:
            return False
        last = self._stale_refreshed.get(sym)
        if last is not None and timedelta() <= now - last < self._STALE_REFRESH_COOLDOWN:
            return False
        self._stale_refreshed[sym] = now
        return True

    async def _stale_refresh(self, sym: str) -> None:
        started = time.monotonic()
        try:
            await self._owner_refresh(sym, self._scan_refresh_left)
        finally:
            self._scan_refresh_left -= time.monotonic() - started

    @classmethod
    def _only_stale_inputs(cls, reasons: Iterable[str]) -> bool:
        """True when the gate refused only for stale inputs a real refresh can fix; a missing
        or unverified thesis (or anything else) is never worth a poll."""
        got = set(reasons or ())
        return bool(got) and got <= cls._REFRESHABLE

    async def _owner_refresh(self, sym: str, timeout_s: float = 10.0) -> None:
        """Refresh the research gate's quote/news inputs before an owner re-verify, so a ladder
        that outlives the quote TTL is judged on a fresh quote, never on a relaxed gate.
        Never raises; a failed refresh only means the gate sees the old input and refuses."""
        if self._research_refresh is None:
            return
        try:
            async with asyncio.timeout(timeout_s):
                await _maybe(self._research_refresh(sym, self._now()))
        except (Exception, TimeoutError) as e:
            logger.warning("owner research refresh for %s failed: %s", sym, type(e).__name__)

    async def _owner_reverify(self, sym: str, proof: Any, reservation_id: str | None) -> str | None:
        """Fresh proof from the gate, which re-reads the focus file and thesis and applies the
        veto latch and any session hold; it must match the proof the structure was sized on."""
        try:
            el = await _maybe(self.gate.is_entry_eligible(sym, self._now(), allow_owner=True,
                                                          owner_lane="option", reservation_id=reservation_id))
        except Exception as e:
            return f"research gate unavailable: {e}"
        fresh = getattr(el, "owner_entry", None) if el is not None and el.ok else None
        if fresh is None:
            reasons = ",".join(getattr(el, "reasons", ()) or ()) if el is not None else ""
            return "owner directive no longer valid" + (f": {reasons}" if reasons else "")
        if (fresh.symbol.upper() != sym or fresh.added != proof.added or fresh.thesis_id != proof.thesis_id
                or fresh.effective_conviction != proof.effective_conviction
                or getattr(fresh, "lane", "option") != "option"):
            return "owner directive or thesis changed"
        return None

    def _owner_proof_problem(self, st: Structure) -> str | None:
        """Synchronous owner re-check right before a rung is sent: the production gate's
        is_entry_eligible is synchronous (symbol, option lane, generation, thesis, grade, hold,
        veto, reservation), then the claim CAS. An awaitable gate can't be asked here: refuse."""
        try:
            el = self.gate.is_entry_eligible(st.underlying, self._now(), allow_owner=True,
                                             owner_lane="option", reservation_id=st.id)
        except Exception as e:
            return f"research gate unavailable: {e}"
        if inspect.isawaitable(el):
            if inspect.iscoroutine(el):
                el.close()
            return "research gate cannot be re-checked synchronously"
        return self._owner_proof_verdict(st, el)

    def _owner_proof_verdict(self, st: Structure, el: Any) -> str | None:
        proof = getattr(el, "owner_entry", None) if el is not None and el.ok else None
        if proof is None:
            return "owner directive no longer valid"
        if proof.added.isoformat() != st.owner_directive_added or proof.thesis_id != st.thesis_id:
            return "owner directive or thesis changed"
        if not self._owner_claim(st.underlying, proof, st.id):
            return "owner directive claim lost"
        return None

    async def _owner_still_valid(self, st: Structure) -> str | None:
        """Re-verify an owner structure before every rung (rung 0 included): same directive,
        not vetoed or held, claim still ours."""
        await self._owner_refresh(st.underlying)
        try:
            el = await _maybe(self.gate.is_entry_eligible(st.underlying, self._now(), allow_owner=True,
                                                          owner_lane="option", reservation_id=st.id))
        except Exception as e:
            return f"research gate unavailable: {e}"
        return self._owner_proof_verdict(st, el)

    async def _try_open(self, c: OptionCandidate, now: datetime) -> ScanOutcome:
        s = self.settings
        sym = c.symbol.upper()
        if self._capability("option_permission_probe"):
            return ScanOutcome(sym, None, "broker requires the typed desk for new options", final=False)
        today = self._today(now)
        owner = c.source == "owner"
        if any(x.underlying == sym for x in self.live()):
            return ScanOutcome(sym, None, "already holds a structure on this underlying", stage="capacity")
        live = self.live()
        if len(live) >= s.max_open_structures:
            return ScanOutcome(sym, None, f"{len(live)} structures open", stage="capacity")
        if in_cooldown(self.cooldowns.get(sym), today):
            return ScanOutcome(sym, None, f"cool-down until {self.cooldowns[sym].until}", stage="capacity")
        if c.story_id and self.is_story_handled(c.story_id):  # news stories and research ideas alike
            return ScanOutcome(sym, None, "story already handled", stage="capacity")
        if c.source == "news":
            if self._news_opens_today(today) >= s.max_news_opens_per_session:
                return ScanOutcome(sym, None, "news-driven option opens for this session used up", stage="capacity")
        # ---- fresh underlying quote first: it also refreshes the shared price
        # health the research gate checks, so a prescan thesis isn't blocked by staleness
        spot, why = await self._spot_now(sym, now)
        if spot is None:
            return ScanOutcome(sym, None, f"underlying {why}", final=False, stage="underlying_quote")
        # ---- research gate (at a time no earlier than the quote just fetched)
        now = max(now, self._now())
        proof = None
        if owner:
            el, proof, problem = await self._owner_proof(c, sym, now)
            if problem:
                return ScanOutcome(sym, None, problem, final=False, stage=_owner_stage(problem))
        else:
            el = await _maybe(self.gate.is_entry_eligible(sym, now))
            if not el.ok and self._only_stale_inputs(el.reasons) and self._may_stale_refresh(sym, now):
                # Option underlyings outside the live news poll (baseline names a TipRanks slice
                # displaced from the research universe) carry no news stamp. Poll them for real,
                # once, then ask the gate again; a failed poll leaves the gate refusing.
                await self._stale_refresh(sym)
                now = max(now, self._now())
                el = await _maybe(self.gate.is_entry_eligible(sym, now))
            if not el.ok:
                return ScanOutcome(sym, None, "research gate: " + ",".join(el.reasons), final=False, stage=_gate_stage(el.reasons))
        direction = Direction.BULLISH if owner else parse_direction(el.direction)
        if direction is None:
            return ScanOutcome(sym, None, f"thesis direction {el.direction} is not tradeable with options", stage="research")
        if c.direction_hint and parse_direction(c.direction_hint) not in (None, direction):
            return ScanOutcome(sym, None, "news direction disagrees with the thesis", stage="research")
        # owner ideas: grades come from the typed proof (owner effective, model raw), never from an
        # ordinary held-review thesis grade
        conv = proof.effective_conviction if proof is not None else el.effective_conviction
        raw_grade = proof.raw_conviction if proof is not None else el.raw_conviction
        # the model's own raw grade may sit below the raw floor only under a current owner proof
        raw_floor = 1 if proof is not None else s.min_raw_conviction
        conv_floor = max(s.min_effective_conviction, s.owner_min_effective_conviction if proof is not None else 0)
        if conv is None or conv < conv_floor or (raw_grade or 0) < raw_floor:
            return ScanOutcome(sym, None, f"conviction {conv} below {conv_floor}", stage="research")
        account = await self.broker.get_account()
        level = account.options_trading_level
        if level is not None and level < 2:
            return ScanOutcome(sym, None, f"options level {level} does not allow buying options", final=False, stage="permission")
        kind = "call" if direction is Direction.BULLISH else "put"
        contracts = await self.broker.get_option_contracts(
            sym, type=kind, expiration_gte=today + timedelta(days=s.min_dte),
            expiration_lte=today + timedelta(days=s.max_dte),
            strike_gte=round(spot * 0.85, 2), strike_lte=round(spot * 1.15, 2))
        contracts = [x for x in contracts if x.get("tradable", True) and x.get("symbol")]
        if not contracts:
            return ScanOutcome(sym, None, "no listed contracts in the window", stage="chain")
        expiries = [date.fromisoformat(x["expiration_date"]) for x in contracts if x.get("expiration_date")]
        exp_choices = candidate_expiries(expiries, today, s, self._calendar_days, limit=self._MAX_EXPIRY_TRIES)
        if not exp_choices:
            return ScanOutcome(sym, None, "no expiry fits the window", stage="chain")
        # level 2 allows long calls/puts only, level 3 adds spreads (A14: fall back, don't block)
        shapes = ("single", "spread") if level is None or level >= 3 else ("single",)
        if owner and conv < s.single_option_min_conviction:
            shapes = tuple(x for x in shapes if x == "spread")  # owner 8: a spread only, never a lone option
            if not shapes:
                return ScanOutcome(sym, None, f"options level {level} allows no spread for an owner idea", final=False, stage="permission")
        # monthly expiries first, then the rest, each nearest the target; the first expiry that
        # gives a valid proposal is used (every proposal rule applies to each attempt)
        tried: list[str] = []
        prop: Proposal | Rejection | None = None
        quotes: dict[str, ContractQuote] = {}
        any_stale = budget_cut = False
        for exp in exp_choices:
            used = self._expiry_tries.get(sym, 0)
            if used >= self._MAX_EXPIRY_TRIES:
                budget_cut = True  # untried expiries remain: not a final answer
                break
            self._expiry_tries[sym] = used + 1
            chosen = {x["symbol"]: x for x in contracts if x.get("expiration_date") == exp.isoformat()}
            quotes = await self._quotes(sorted(chosen), chosen)
            # judge each attempt's quotes against the real time after the fetch, never the
            # scan's start: a later expiry must not pass on quotes aged by earlier attempts
            now = max(now, self._now())
            prop = build_proposal(underlying=sym, direction=direction, conviction=conv, spot=spot,
                                  chain=list(quotes.values()), today=today, now=now, s=s,
                                  trading_days=self._calendar_days, shapes=shapes)
            if not isinstance(prop, Rejection):
                break
            tried.append(f"{exp.isoformat()}: {prop.reason}")
            any_stale = any_stale or _stale_only(prop.reason)
        if not isinstance(prop, Proposal):
            if not tried:
                return ScanOutcome(sym, None, "expiry pricing budget used this scan", final=False, stage="structure")
            # an expiry refused only for quote age may pass on fresh quotes: not a final answer
            return ScanOutcome(sym, None, "; ".join(tried), final=not (any_stale or budget_cut), stage="structure")
        leg_quotes = {lg.symbol: quotes.get(lg.symbol) for lg in prop.legs}
        # ---- sizing and risk
        if el.generated_at is None:
            return ScanOutcome(sym, None, "thesis has no generation time", stage="research")
        try:
            controls = await _maybe(self._risk_controls())
        except Exception as e:  # e.g. an invalid drawdown record: refuse entries
            await self._alert("critical", "Options entries refused: risk state unreadable", str(e),
                              key="opt-risk-state")
            return ScanOutcome(sym, None, f"risk state unavailable: {e}", final=False, stage="risk")
        halted = _drawdown_halts_options(controls, self._config)
        ladder = self._open_ladder(prop)
        if not ladder:
            return ScanOutcome(sym, None, "no limit price meets the reward/risk floor", stage="pricing")
        worst = round(ladder[-1] * MULTIPLIER, 2)  # budgets hold even at the last rung
        sizing = size_structure(worst, equity=float(account.equity),
                                open_max_loss=self.open_max_loss(), open_count=len(self.live()), s=s,
                                drawdown_halt=halted)
        if sizing.qty < 1:
            return ScanOutcome(sym, None, sizing.reason, stage="sizing")
        sid = new_structure_id()
        # re-read the underlying just before the risk check: the risk layer judges the
        # analysis price by its real quote time (option quotes were checked by mark_problem)
        spot2, why = await self._spot_now(sym, self._now())
        if spot2 is None:
            return ScanOutcome(sym, None, f"underlying {why}", final=False, stage="underlying_quote")
        if abs(spot2 - spot) > spot * s.max_underlying_move_pct:
            return ScanOutcome(sym, None, f"underlying moved {spot:.2f} -> {spot2:.2f} while pricing", final=False, stage="underlying_quote")
        spot, quote_at = spot2, self._spot_at[sym.upper()]
        intent = TradeIntent(
            kind=TradeKind.OPTION_OPEN, symbol=sym, qty=Decimal(sizing.qty),
            raw_conviction=raw_grade, effective_conviction=conv, minimum_conviction=conv_floor,
            option_max_loss=Decimal(str(sizing.max_loss)), option_cash_debit=Decimal(str(sizing.debit_cash)),
            structure_id=sid, signal_at=proof.generated_at if proof is not None else el.generated_at, quote_at=quote_at, analysis_price=Decimal(str(spot)),
        )
        # final risk recheck -> write-ahead reservation under the shared capital lock, so an
        # equity lane can't size from the same free cash at the same moment
        if proof is not None:
            await self._owner_refresh(sym)  # network outside the lock; the in-lock re-verify is local
        async with self._capital_lock_cm():
            full_controls = RiskControls(
                pause_new_buys=getattr(controls, "pause_new_buys", False),
                drawdown=getattr(controls, "drawdown", RiskControls().drawdown),
                option_commitments=self.commitments(),
                **({"owner_entry": proof} if proof is not None else {}),
            )
            try:
                snap = await _maybe(self._snapshot())
                bp_why = await self._options_bp_problem(sizing.debit_cash)
                if bp_why:
                    return ScanOutcome(sym, None, bp_why, final=False, stage="sizing")
                # re-sample the clock after every await: the snapshot and quote are judged
                # against the real time of the risk check, never the scan's start
                risk_now = self._now()
                verdict = self.risk.evaluate_trade(snap, intent, now=risk_now, controls=full_controls)
            except BrokerError:
                raise
            except Exception as e:  # risk unavailable -> no entry
                return ScanOutcome(sym, None, f"risk check unavailable: {e}", final=False, stage="risk")
            if not verdict.ok:
                return ScanOutcome(sym, None, "risk: " + "; ".join(verdict.reasons), stage="risk")
            existing = getattr(verdict, "allowed_existing_breaches", ()) or ()
            if existing:
                self._j("options.risk_existing_breaches", symbol=sym, structure_id=sid,
                        breaches=[{"kind": getattr(b, "kind", None), "key": getattr(b, "key", None),
                                   "value": str(getattr(b, "value", "")), "cap": str(getattr(b, "cap", ""))}
                                  for b in existing])
            ok, why = await self._gate("entry")
            if not ok:
                return ScanOutcome(sym, None, f"market gate: {why}", final=False, stage="gate")
            # option legs re-judged against the real clock before anything is claimed or reserved
            bad = self._legs_problem(leg_quotes)
            if bad:
                return ScanOutcome(sym, None, bad, final=False, stage="pricing")
            if proof is not None:
                if self._owner_book_used(sym, proof.added.isoformat()):
                    return ScanOutcome(sym, None, "owner directive already used for an option structure", stage="owner")
                # re-verify from the gate (focus file, thesis, veto latch, session hold) under the
                # capital lock, immediately before the claim (F1c/F3)
                why = await self._owner_reverify(sym, proof, None)
                if why:
                    return ScanOutcome(sym, None, why, final=False, stage=_owner_stage(why))
                bad = self._legs_problem(leg_quotes)
                if bad:
                    return ScanOutcome(sym, None, bad, final=False, stage="pricing")
                if not self._owner_claim(sym, proof, sid):
                    return ScanOutcome(sym, None, "owner directive claim refused (used, vetoed or unavailable)", stage="owner")
            st = self._new_structure(sid, prop, sizing.qty, sizing.max_loss, c, el, now)
            if proof is not None:
                st.owner_directive_added = proof.added.isoformat()
                st.conviction = conv  # owner effective grade from the proof
                st.note(f"owner-backed: directive added {st.owner_directive_added}, model raw "
                        f"{raw_grade}, owner {conv}")
            st.open_client_id = _cid("open", st.id)
            self.structures.append(st)
            self._save()  # write-ahead: from here the commitment is visible to every lane
        return await self._submit_open(st, prop, now, leg_quotes)

    def _margin_enabled(self) -> bool:
        cfg = self._config
        if cfg is None:
            from stock_agent.config import Config as cfg  # noqa: N813
        return bool(getattr(cfg, "MARGIN_ENABLED", True))

    async def _options_bp_problem(self, debit: float) -> str | None:
        """Long options cannot be bought on margin (A13h): the debit must fit the broker's
        options buying power (fallback: non-marginable buying power, then cash). Never
        margin buying power. With MARGIN_ENABLED=false the old cash-only rule applies. The broker already nets its open orders out of buying power
        (https://docs.alpaca.markets/us/docs/orders-at-alpaca, stated for buying power in
        general); our pending structures not yet acknowledged by the broker are also deducted."""
        account = await self.broker.get_account()
        source, bp = None, None
        names = ("options_buying_power", "non_marginable_buying_power", "cash") if self._margin_enabled() else ("cash",)
        for name in names:
            v = _f(getattr(account, name, None))
            if v is not None:
                source, bp = name, v
                break
        if bp is None:
            return "options buying power unavailable"
        reserved = round(sum(st.max_loss or 0.0 for st in self.live()
                             if st.st is StructState.PENDING and not st.open_order_id), 2)
        free = bp - reserved
        if debit > free + 1e-9:
            return (f"options buying power: debit {debit:.2f} exceeds {source} {bp:.2f}"
                    + (f" less {reserved:.2f} reserved for pending option orders" if reserved else ""))
        return None

    def _new_structure(self, sid, prop: Proposal, qty, max_loss, c: OptionCandidate, el, now) -> Structure:
        return Structure(
            id=sid, underlying=prop.underlying, strategy=prop.strategy.value, direction=prop.direction.value,
            qty=qty, expiry=prop.expiry.isoformat(),
            legs=[Leg(lg.symbol, lg.side, lg.type, lg.strike, lg.expiry.isoformat(), lg.ratio) for lg in prop.legs],
            state=StructState.PENDING.value,
            source=c.source if c.source in ("news", "scan", "research", "owner") else "scan",
            thesis_id=el.thesis_id, conviction=el.effective_conviction, story_id=c.story_id,
            opened_at=now.isoformat(), width=prop.width, max_loss=max_loss, limit_debit=prop.limit_debit,
            entry_greeks={"delta": prop.delta, "iv": prop.iv, "spot": prop.spot, "mid_debit": prop.mid_debit,
                          "natural_debit": prop.natural_debit},
        )

    def _open_body(self, st: Structure, limit: float) -> dict:
        return self._open_body_for(st.legs, st.qty, limit, st.open_client_id)

    @staticmethod
    def _open_body_for(legs: Sequence[Leg | LegSpec], qty: int, limit: float, cid: str | None) -> dict:
        if len(legs) == 1:
            lg = legs[0]
            return {"symbol": lg.symbol, "side": "buy", "qty": str(qty), "type": "limit",
                    "time_in_force": "day", "limit_price": f"{limit:.2f}", "position_intent": "buy_to_open",
                    "client_order_id": cid}
        return {
            "order_class": "mleg", "qty": str(qty), "type": "limit", "time_in_force": "day",
            "limit_price": f"{limit:.2f}", "client_order_id": cid,
            "legs": [{"symbol": lg.symbol, "side": lg.side, "ratio_qty": str(lg.ratio),
                      "position_intent": "buy_to_open" if lg.side == "buy" else "sell_to_open"} for lg in legs],
        }

    def _open_ladder(self, prop: Proposal) -> list[float]:
        """Limit debits to try, from near mid towards the natural price, never above
        the price that still meets the reward/risk floor for a spread."""
        s = self.settings
        cap = prop.natural_debit
        if prop.width is not None:
            cap = min(cap, prop.width / (1.0 + s.min_reward_risk))
        out: list[float] = []
        for frac in (s.limit_slippage_frac, 0.6, 1.0):
            px = prop.mid_debit + max(prop.natural_debit - prop.mid_debit, 0.0) * frac
            px = min(round(px + 0.004999, 2), round(cap, 2))
            if px > 0 and (not out or px > out[-1]):
                out.append(px)
        if prop.limit_debit not in out and prop.limit_debit <= cap:
            out = sorted(set(out) | {prop.limit_debit})
        return out

    @staticmethod
    def _owner_journal(st: Structure) -> dict:
        return {"owner_directive_added": st.owner_directive_added} if st.source == "owner" else {}

    def _legs_problem(self, leg_quotes: dict[str, ContractQuote | None]) -> str | None:
        """The proposal's leg quotes judged against the clock now, with the opening rules."""
        t = self._now()
        for sym, q in leg_quotes.items():
            if q is None:
                return f"leg {sym} has no quote"
            bad = quote_problem(q, t, self.settings, need_oi=True)
            if bad:
                return f"leg {sym} {bad}"
        return None

    async def _requote_legs(self, leg_quotes: dict[str, ContractQuote | None]) -> dict[str, ContractQuote | None]:
        """Fresh snapshots for the legs; open interest (a prior-day figure from the listing)
        is carried over. Any failure leaves a leg without a quote, so the rung is not sent."""
        try:
            fresh = await self._quotes(sorted(leg_quotes))
        except BrokerError as e:
            logger.warning("options leg re-quote failed: %s", e)
            return dict.fromkeys(leg_quotes)
        out: dict[str, ContractQuote | None] = {}
        for sym, old in leg_quotes.items():
            q = fresh.get(sym)
            out[sym] = (dc_replace(q, open_interest=old.open_interest)
                        if q is not None and old is not None else None)
        return out

    async def _submit_open(self, st: Structure, prop: Proposal, now: datetime,
                           leg_quotes: dict[str, ContractQuote | None]) -> ScanOutcome:
        """Send the open ladder for a structure already reserved (write-ahead) in the book."""
        self._j("options.open_submitted", structure_id=st.id, underlying=st.underlying, strategy=st.strategy,
                direction=st.direction, qty=st.qty, expiry=st.expiry, legs=[lg.symbol for lg in st.legs],
                limit_debit=prop.limit_debit, max_loss=st.max_loss, thesis_id=st.thesis_id,
                conviction=st.conviction, source=st.source, story_id=st.story_id, greeks=st.entry_greeks,
                **self._owner_journal(st))
        order = None
        stop: tuple[str, str] | None = None  # (stage, reason) when a rung was not sent
        for attempt, limit in enumerate(self._open_ladder(prop)):  # same ladder as sized
            # every rung, rung 0 included: (1) re-read the legs (later rungs; a rung waits up
            # to fill_wait_seconds), (2) owner refresh/validation (slow), (3) market gate as
            # the LAST await, (4) synchronous only: write-ahead, owner proof + claim re-check,
            # leg check, then the submit. A failed (4) restores the safe zero-fill state.
            if attempt:
                leg_quotes = await self._requote_legs(leg_quotes)
            if st.source == "owner":
                why = await self._owner_still_valid(st)
                if why:
                    stop = ("owner", why)
            if stop is None:
                ok, why = await self._gate("entry")
                if not ok:
                    stop = ("gate", f"market gate: {why}")
            prior = (st.state, st.zero_fill_confirmed, st.open_client_id)
            if stop is None:
                if attempt:
                    st.open_client_id = _cid("open", st.id, attempt)
                st.state = StructState.PENDING.value
                st.zero_fill_confirmed = False
                self._save()
                why = self._owner_proof_problem(st) if st.source == "owner" else None
                stale = self._legs_problem(leg_quotes)
                if why:
                    stop = ("owner", why)
                elif stale:
                    stop = ("pricing", stale)
            if stop is not None:
                # nothing sent for this rung. Rung 0: no order ever existed, a definite local
                # no-send. Later rungs: restore the previous rung's own terminal state (the
                # loop only continues on VOID with a broker-confirmed zero fill); never certify.
                st.note(f"open stopped before rung {attempt}: {stop[1]}")
                if attempt:
                    st.state, st.zero_fill_confirmed, st.open_client_id = prior
                else:
                    st.state = StructState.VOID.value
                    st.zero_fill_confirmed = True
                if attempt == 0:  # no order ever sent: no answer for the story
                    st.open_never_sent = True
                    if st.story_id:
                        st.note(f"story {st.story_id} left open (no order sent)")
                        st.story_id = None
                self._save()
                break
            # the reservation stays at the sized ceiling (top rung) until the order is
            # terminal; _apply_open_order then sets max loss from the actual fill
            st.limit_debit = limit
            try:
                order = await self.broker.submit_raw_order(self._open_body(st, limit))
            except BrokerError as e:
                if e.uncertain:
                    st.note(f"open submit uncertain: {e.kind}")
                    self._save()
                    raise
                st.state = StructState.VOID.value
                st.zero_fill_confirmed = True  # definitive broker rejection: nothing was placed
                st.note(f"open rejected: {e.message}")
                self._save()
                await self._owner_settle(st)  # F2: a definitive rejection frees the owner shot now
                if self.settings.exec_v2:
                    # slice C: broker market rules ("expires soon", expiring-today limit, contract
                    # not tradable) end the idea quietly; account problems and bugs still page
                    cls = classify_error(e)
                    if not cls.alert:
                        self._j("options.open_skipped", structure_id=st.id, underlying=st.underlying,
                                error_class=cls.kind.value, message=e.message)
                        return ScanOutcome(st.underlying, None, f"order rejected ({cls.kind.value}): {e.message}",
                                           final=cls.final)
                await self._rejected(st, "buy", st.qty, e.message, f"Options open rejected: {st.underlying}",
                                     key=f"opt-open-{st.id}")
                return ScanOutcome(st.underlying, None, f"order rejected: {e.message}", stage="order")
            st.open_order_id = order.id
            self._save()
            order = await self._wait_or_cancel(order)
            self._apply_open_order(st, order)
            self._save()
            await self._prove_leg_fills(st, order)
            if not (st.st is StructState.VOID and st.zero_fill_confirmed):
                break  # filled, partial, or no confirmed zero fill: never a further rung
        await self._owner_settle(st)
        if st.st is StructState.OPEN:
            self._j("options.opened", structure_id=st.id, underlying=st.underlying, strategy=st.strategy,
                    direction=st.direction, qty=st.qty, entry_debit=st.entry_debit, max_loss=st.max_loss,
                    width=st.width, expiry=st.expiry, thesis_id=st.thesis_id, greeks=st.entry_greeks,
                    conviction=st.conviction, source=st.source, **self._owner_journal(st))
            max_profit = (round((st.width - st.entry_debit) * MULTIPLIER * st.qty, 2)
                          if st.width is not None and st.entry_debit is not None else None)
            if not await self._notify(
                    "send_option_structure_opened", underlying=st.underlying, strategy=st.strategy,
                    legs_summary=self._legs_summary(st), debit_total=round((st.entry_debit or 0) * MULTIPLIER * st.qty, 2),
                    max_loss=st.max_loss, max_profit=max_profit, expiry=st.expiry, conviction=st.conviction,
                    origin={"news": "NEWS", "owner": "OWNER"}.get(st.source, "SCHEDULED"), reason=st.thesis_id or ""):
                await self._alert("info", f"Options opened: {st.underlying} {st.strategy}",
                                  f"{st.qty} x {st.expiry}, debit {st.entry_debit:.2f}, max loss {st.max_loss:.0f}",
                                  key=f"opt-open-{st.id}")
            return ScanOutcome(st.underlying, st.id, "opened")
        if st.st is StructState.PENDING:
            return ScanOutcome(st.underlying, None, "open order still working", final=False, stage="order")
        if stop is not None and _never_sent(st):  # definite local no-send: retryable
            return ScanOutcome(st.underlying, None, stop[1], final=False, stage=stop[0])
        if stop is not None:  # an earlier rung was sent and ended with no fill: master's "not filled"
            return ScanOutcome(st.underlying, None, f"not filled; later rung stopped: {stop[1]}", stage="order")
        return ScanOutcome(st.underlying, None, f"not filled ({order.status if order else 'not sent'})", stage="order")

    async def _wait_or_cancel(self, order: BrokerOrder) -> BrokerOrder:
        s = self.settings
        order = await self.broker.wait_terminal(order.id, timeout_s=s.fill_wait_seconds, poll_s=s.fill_poll_seconds)
        if order.is_terminal:
            return order
        await self.broker.cancel_order(order.id)
        order = await self.broker.wait_terminal(order.id, timeout_s=30, poll_s=s.fill_poll_seconds)
        if not order.is_terminal:
            raise OptionsError(f"cancel of order {order.id} not confirmed (status {order.status})")
        return order

    @staticmethod
    def _net_fill(order: BrokerOrder, legs: list[Leg], closing: bool) -> tuple[int, float | None]:
        """(filled structures, net per-share price: + paid / - received from our side's view).
        For an opening order the result is the debit paid; for a closing order the
        credit received is returned as a positive number."""
        if order.legs:
            by_sym = {lg.symbol: lg for lg in order.legs}
            parent_qty = order.qty or 0
            filled = int(round(order.filled_qty or 0))
            if not filled:
                leg_q = [by_sym[lg.symbol].filled_qty / max(lg.ratio, 1) for lg in legs if lg.symbol in by_sym]
                filled = int(round(min(leg_q))) if leg_q and len(leg_q) == len(legs) else 0
            if filled <= 0:
                return 0, None
            net = 0.0
            for lg in legs:
                bo = by_sym.get(lg.symbol)
                if bo is None or bo.filled_avg_price is None:
                    return filled, None
                px = bo.filled_avg_price * lg.ratio
                net += px if bo.side == "buy" else -px
            _ = parent_qty
            return filled, round(-net if closing else net, 4)
        filled = int(round(order.filled_qty or 0))
        if filled <= 0 or order.filled_avg_price is None:
            return filled, None
        return filled, round(order.filled_avg_price, 4)

    def _apply_open_order(self, st: Structure, order: BrokerOrder) -> None:
        st.open_order_id = order.id
        if order.status == _FILLED or (order.is_terminal and (order.filled_qty or 0) > 0):
            filled, debit = self._net_fill(order, st.legs, closing=False)
            if filled <= 0:
                st.state = StructState.VOID.value
                return
            st.qty = filled
            st.entry_debit = debit if debit is not None else st.limit_debit
            if debit is None:
                st.note("leg fill prices missing; entry debit from the limit price")
            st.max_loss = round((st.entry_debit or 0) * MULTIPLIER * filled, 2)
            st.state = StructState.OPEN.value
            if st.reservation is not None or self.is_v2(st):
                self._v2_after_fill(st)  # every fill path (submit, reconcile, restart): payoff max loss
                self._note_leg_fills(st, order, "open")
        elif order.is_terminal:
            st.state = StructState.VOID.value
            st.zero_fill_confirmed = (order.filled_qty or 0) == 0
            st.note(f"open order ended {order.status} with no fill")

    # ============================================================== reconcile
    async def reconcile(self, now: datetime | None = None) -> ReconcileReport:
        async with self._lock:
            self._ensure_loaded()
            return await self._reconcile_locked(now or self._now())

    async def _reconcile_locked(self, now: datetime) -> ReconcileReport:
        """Two-way: book -> broker and broker -> book. Reads everything first;
        a failed read raises before anything is changed."""
        positions: list[BrokerPosition] = await self.broker.get_positions()
        pending_orders: dict[str, BrokerOrder | None] = {}
        for st in self.structures:
            if st.st is StructState.PENDING and st.open_client_id:
                pending_orders[st.id] = await self.broker.get_order_by_client_id(st.open_client_id)
            elif st.st is StructState.CLOSING and st.close_client_id:
                pending_orders[st.id] = await self.broker.get_order_by_client_id(st.close_client_id)
        live_dates = [st.opened_at for st in self.live() if st.opened_at]
        since = min(live_dates) if live_dates else None
        after = (_parse_ts(since) - timedelta(days=1)) if since else now - timedelta(days=10)
        # unfiltered read + local filter, as reconcile.py does
        raw = await self.broker.get_activities(None, after=after)
        activities = [a for a in raw or [] if _activity_type(a) in OPTION_ACTIVITY_TYPES]

        rep = ReconcileReport()
        terminal_seen: list[tuple[Structure, BrokerOrder]] = []
        # 1. orders in flight
        for st in self.structures:
            if st.id not in pending_orders:
                continue
            o = pending_orders[st.id]
            if st.st is StructState.PENDING:
                if o is None:
                    st.state = StructState.VOID.value
                    st.note("no broker order under the client id; voided")
                else:
                    self._apply_open_order(st, o)
                    if o.is_terminal:
                        terminal_seen.append((st, o))
                if st.st is StructState.VOID:
                    await self._owner_settle(st)  # F2: release a confirmed zero fill, alert otherwise
            elif st.st is StructState.CLOSING:
                if o is None:
                    st.state = StructState.OPEN.value
                    st.note("closing order not found at broker; back to open")
                elif o.is_terminal:
                    self._apply_close_order(st, o, now)
                    terminal_seen.append((st, o))
                    if st.st is StructState.CLOSED:
                        rep.closed.append(st.id)

        # 2. positions vs book
        opt_pos = {p.symbol: p for p in positions if p.is_option}
        broker_qty = {sym: int(round(p.qty)) for sym, p in opt_pos.items()}
        expected: dict[str, int] = {}
        holders: dict[str, list[Structure]] = {}
        for st in self.structures:
            if st.st in (StructState.OPEN, StructState.CLOSING, StructState.UNKNOWN, StructState.REPAIR):
                for sym, q in st.expected_positions().items():
                    expected[sym] = expected.get(sym, 0) + q
                    holders.setdefault(sym, []).append(st)
        ev = evidence_by_symbol(activities, None)
        touched: set[str] = set()
        for sym in sorted(set(expected) | set(broker_qty)):
            e, b = expected.get(sym, 0), broker_qty.get(sym, 0)
            if e == b:
                continue
            if e == 0:
                continue  # extra broker legs are adopted below
            if b == 0:
                for st in holders.get(sym, []):
                    touched.add(st.id)
            else:
                for st in holders.get(sym, []):
                    if st.st is not StructState.UNKNOWN:
                        st.state = StructState.UNKNOWN.value
                        st.note(f"{sym}: book {e}, broker {b}")
                    rep.mismatched.append(st.id)
        for st in self.structures:
            if st.id not in touched:
                if st.st is StructState.UNKNOWN and st.id not in rep.mismatched and all(
                        broker_qty.get(s, 0) == q for s, q in st.expected_positions().items()):
                    st.state = StructState.OPEN.value
                    st.note("broker matches again; back to open")
                continue
            self._resolve_missing(st, broker_qty, ev, rep, now)

        # 3. adopt broker legs no structure claims (never legs of an order still in flight)
        in_flight = {lg.symbol for st in self.structures if st.st is StructState.PENDING for lg in st.legs}
        claimed: set[str] = set()
        for st in self.structures:
            if st.st in (StructState.OPEN, StructState.CLOSING, StructState.UNKNOWN, StructState.REPAIR):
                claimed.update(lg.symbol for lg in st.legs)
        extras = [_Pos(sym, broker_qty[sym], p.avg_entry_price) for sym, p in opt_pos.items()
                  if sym not in claimed and sym not in in_flight and broker_qty[sym] != 0]
        if extras:
            # real-money epoch: never adopt a leg the bot did not create (watch-only), nor one
            # the core reconcile has not classified yet (held for the next round)
            ok, held = live_hooks.split_adoptable(self.store, [x.symbol for x in extras])
            if held:
                self._j("options.adoption_held", symbols=sorted(held), reason="watch-only or not yet classified")
            extras = [x for x in extras if x.symbol in ok]
        if extras:
            for st in adopt_positions(extras, now, self.meta.get("legacy_hints")):
                self.structures.append(st)
                rep.adopted.append(st.id)
                if st.st is StructState.REPAIR:
                    rep.repair.append(st.id)
                self._j("options.adopted", structure_id=st.id, underlying=st.underlying, strategy=st.strategy,
                        qty=st.qty, expiry=st.expiry, legs=[lg.symbol for lg in st.legs], state=st.state)

        # 4. short stock anywhere is a repair item
        for p in positions:
            if p.is_equity and p.is_short:
                rep.short_stock[p.symbol] = p.qty
        rep.unknown = [st.id for st in self.structures if st.st is StructState.UNKNOWN]
        rep.repair = sorted(set(rep.repair) | {st.id for st in self.structures if st.st is StructState.REPAIR})
        if self.meta.pop("rebuild", None) is not None:
            self.load_error = None
        self.meta["last_reconcile"] = now.isoformat()
        self.meta["last_reconcile_clean"] = rep.clean
        self._save()
        if rep.unknown:
            await self._alert("critical", "Options book disagrees with the broker",
                              f"{len(rep.unknown)} structure(s) unknown; new option entries blocked",
                              key="opt-unknown")
        for sid in rep.unknown:
            if sid not in self.meta.get("journaled_unknown", []):
                self._j("options.reconcile_unknown", structure_id=sid)
        self.meta["journaled_unknown"] = rep.unknown
        for st, o in terminal_seen:  # venue executions for every terminal attempt (R6 ruling)
            await self._prove_leg_fills(st, o)
        await self._flush_closed(now)
        return rep

    def _resolve_missing(self, st: Structure, broker_qty: dict[str, int], ev: dict, rep: ReconcileReport,
                         now: datetime) -> None:
        """Some legs of `st` are gone at the broker. Close them only with evidence."""
        gone, remaining, values = [], [], {}
        opened = _parse_ts(st.opened_at) if st.opened_at else None
        for lg in st.legs:
            if broker_qty.get(lg.symbol, 0) == 0:
                acts = [a for a in ev.get(lg.symbol, []) if _after_open(a, opened)]
                v = leg_close_value(lg, acts)
                if v is None:
                    if any(broker_qty.get(x.symbol, 0) != 0 for x in st.legs):
                        # other legs are still held: never wait on a possibly naked leg,
                        # close what is left under the repair rule
                        v = (0.0, "unexplained")
                        st.note(f"{lg.symbol} gone at broker with no record; repairing the rest")
                    else:
                        st.state = StructState.UNKNOWN.value
                        st.note(f"{lg.symbol} gone at broker with no fill/expiry/exercise/assignment record")
                        return
                values[lg.symbol] = v
                gone.append(lg)
            else:
                remaining.append(lg)
        kinds = {v[1] for v in values.values()}
        if kinds & {"exercised", "assigned"}:
            events: list[dict[str, Any]] = []
            follow_up = (
                "Remaining option leg(s) queued for repair; stock trim/cover policy applies."
                if remaining
                else "Option structure closed on delivery; stock trim/cover policy applies."
            )
            for lg in gone:
                kind_str = values[lg.symbol][1]
                if kind_str not in ("exercised", "assigned"):
                    continue
                receives_shares = (lg.side == "buy" and lg.type == "call") or (lg.side == "sell" and lg.type == "put")
                shares_delta = (1 if receives_shares else -1) * MULTIPLIER * lg.ratio * st.qty
                events.append(
                    {
                        "event_kind": "exercise" if kind_str == "exercised" else "assignment",
                        "option_symbol": lg.symbol,
                        "shares_delta": shares_delta,
                        "strike": lg.strike,
                        "cash_impact_usd": round(-shares_delta * lg.strike, 2),
                        "follow_up_action": follow_up,
                        "quote_grade": st.quote_grade,
                    }
                )
            rep.deliveries.append(
                {
                    "structure_id": st.id,
                    "underlying": st.underlying,
                    "legs": {k: v[1] for k, v in values.items()},
                    "events": events,
                }
            )
        if remaining:
            # Legs went separately (early assignment, broker liquidation of one leg ...).
            st.legs = remaining
            short_left = any(lg.side == "sell" for lg in remaining)
            st.state = StructState.REPAIR.value
            st.note(f"legs closed separately ({', '.join(f'{k}:{v[1]}' for k, v in values.items())}); "
                    f"{'orphan short leg' if short_left else 'orphan long leg'} to close")
            st.exit_reason = st.exit_reason or ExitReason.REPAIR.value
            rep.repair.append(st.id)
            self._j("options.repair", structure_id=st.id, underlying=st.underlying,
                    gone={k: v[1] for k, v in values.items()}, remaining=[lg.symbol for lg in remaining])
            return
        st.closed_at = now.isoformat()
        st.state = StructState.CLOSED.value
        if kinds <= {"fill", "expired"} and st.entry_debit is not None:
            credit = sum(lg.sign * lg.ratio * values[lg.symbol][0] for lg in st.legs)
            st.exit_credit = round(credit, 4)
            st.realized_pnl = st.final_pnl(credit)
            self._record_result(st, now)
        else:
            st.realized_pnl = None
            st.note("closed by exercise/assignment; P&L completes in the stock book")
        st.exit_reason = st.exit_reason or ("expired" if "expired" in kinds else
                                            "delivered" if kinds & {"exercised", "assigned"} else "closed_at_broker")
        rep.closed.append(st.id)
        self._j("options.closed", structure_id=st.id, underlying=st.underlying, strategy=st.strategy,
                reason=st.exit_reason, realized_pnl=st.realized_pnl, exit_credit=st.exit_credit,
                entry_debit=st.entry_debit, evidence={k: v[1] for k, v in values.items()},
                thesis_id=st.thesis_id)
        self._closed_queue.append(st.id)

    def _record_result(self, st: Structure, now: datetime) -> None:
        if st.realized_pnl is None:
            return
        cd = self.cooldowns.get(st.underlying) or Cooldown(st.underlying)
        self.cooldowns[st.underlying] = apply_result(cd, st.realized_pnl, self._today(now), self.settings,
                                                     self._add_trading_days)

    # ================================================================ monitor
    async def monitor(self, now: datetime | None = None) -> MonitorOutcome:
        """Reconcile, repair, then apply the exit rules. Runs in every mode
        except that `off` only repairs."""
        now = now or self._now()
        out = MonitorOutcome()
        async with self._lock:
            self._ensure_loaded()
            try:
                out.reconcile = await self._reconcile_locked(now)
            except BrokerError as e:
                out.skipped = f"reconcile failed: {e}"
                await self._alert("critical", "Options reconcile failed", str(e), key="opt-reconcile")
                return out
            due = await self._r10_inflight_due(now)  # before the gate: breaches alert pre-open
            ok, why = await self._gate("exit")
            if not ok:
                out.skipped = f"market gate: {why}"
                self._save()
                return out
            for st in due:
                await self._r10_resolve_working(st, now, out)
            await self._repair(now, out)
            if not self.mode.may_manage:
                return out
            watch = live_hooks.watch_only_contracts(self.store)
            for st in list(self.structures):
                if st.st is not StructState.OPEN:
                    continue
                if watch and any(lg.symbol in watch for lg in st.legs):
                    continue  # watch-only (not the bot's): never closed or rolled
                try:
                    v2 = self.is_v2(st)  # new-family structures exit on their own tables and signs
                    reason = await self._managed_exit_reason(st, now, v2=v2)
                    if reason is None:
                        continue
                    res = await (self._close_v2(st, reason, now) if v2 else self._close(st, reason, now))
                    out.exits.append((st.id, reason.value, res))
                except BrokerError as e:
                    out.exits.append((st.id, "error", str(e)))
                    await self._alert("critical", f"Options exit failed: {st.underlying}", str(e),
                                      key=f"opt-exit-{st.id}")
                    if e.uncertain:
                        break
            self._save()
        return out

    async def _managed_exit_reason(self, st: Structure, now: datetime, *, v2: bool) -> ExitReason | None:
        ibkr = broker_name(self._config) == "ibkr"
        if ibkr and st.underlying == "XSP" and (st.expiry_date - self._today(now)).days <= 7:
            # The deadline is a reduction, not discretionary profit-taking, and
            # never depends on the quote, carrying entity or day-trade count.
            return ExitReason.DTE_EXIT
        reason = await (self._exit_due_v2(st, now) if v2 else self._exit_due(st, now))
        if ibkr and reason is ExitReason.PROFIT_TARGET and await self._reserve_day_trade(st, now):
            return None
        return reason

    async def _reserve_day_trade(self, st: Structure, now: datetime) -> bool:
        """Only called for discretionary profit exits; uncertain open provenance is treated as same-day."""
        try:
            opened = datetime.fromisoformat(st.opened_at or "")
            if opened.utcoffset() is not None and self._today(opened) < self._today(now):
                return False
        except ValueError:
            pass
        try:
            async with asyncio.timeout(3):
                snapshot = await _maybe(self._snapshot())
        except Exception:
            return True  # no risk exit ever reaches this read
        cap = getattr(snapshot, "margin_capacity", None)
        decision_at = max(now, self._now())
        if (not isinstance(cap, MarginCapacity) or not cap.ready or cap.currency != "USD"
                or cap.at.utcoffset() is None or not timedelta(0) <= decision_at - cap.at <= ACCOUNT_MAX_AGE):
            return True
        if cap.regime is MarginRegime.CASH:
            return False
        remaining = cap.day_trades_remaining
        return type(remaining) is not int or remaining < -1 or 0 <= remaining <= 1

    async def _repair(self, now: datetime, out: MonitorOutcome) -> None:
        rep = out.reconcile
        if rep is None:
            return
        watch = live_hooks.watch_only_contracts(self.store)
        for sym, qty in rep.short_stock.items():
            if sym in watch:
                continue  # a short the bot did not create is watch-only: never covered by the bot
            if self._cover_short is None:
                await self._alert("critical", f"Short stock {sym}", f"{qty} shares short and no cover service",
                                  key=f"opt-short-{sym}")
                continue
            try:
                await self._cover_short(sym, reason="assignment")
                out.repairs.append(f"cover {sym}")
                self._j("options.repair", action="cover_short", symbol=sym, qty=qty)
            except Exception as e:
                await self._alert("critical", f"Short stock cover failed: {sym}", str(e), key=f"opt-short-{sym}")
        for st in [s for s in self.structures if s.st is StructState.REPAIR]:
            if watch and any(lg.symbol in watch for lg in st.legs):
                continue  # watch-only legs are never repaired by the bot
            try:
                res = await self._close(st, ExitReason.REPAIR, now)
                out.repairs.append(f"close {st.id}: {res}")
            except BrokerError as e:
                await self._alert("critical", f"Options repair failed: {st.underlying}", str(e),
                                  key=f"opt-repair-{st.id}")
        for d in rep.deliveries:
            delivered_typed = False
            for ev in d.get("events") or ():
                if await self._notify(
                    "alert_option_assignment",
                    underlying=d["underlying"],
                    event_kind=ev["event_kind"],
                    option_symbol=ev["option_symbol"],
                    shares_delta=ev["shares_delta"],
                    strike=ev["strike"],
                    cash_impact_usd=ev["cash_impact_usd"],
                    follow_up_action=ev["follow_up_action"],
                    quote_grade=ev.get("quote_grade"),
                    event_id=f"{d['structure_id']}:{ev['option_symbol']}",
                ):
                    delivered_typed = True
            if not delivered_typed:
                await self._alert("critical", f"Option delivery on {d['underlying']}",
                                  f"exercise/assignment moved shares ({d['legs']}); trim policy applies",
                                  key=f"opt-delivery-{d['structure_id']}")

    async def _exit_due(self, st: Structure, now: datetime) -> ExitReason | None:
        s = self.settings
        today = self._today(now)
        days_left = self._trading_days(today, st.expiry_date)
        if days_left is None and st.expiry_date <= today:
            days_left = 0
        try:
            quotes = await self._quotes([lg.symbol for lg in st.legs])
        except BrokerError as e:  # no marks: the time exit and repairs still run
            if e.uncertain or e.kind in ("auth",):
                raise
            quotes = {}
        bad = {lg.symbol: mark_problem(quotes.get(lg.symbol), now, s) for lg in st.legs}
        bad = {k: v for k, v in bad.items() if v}
        value_mid = None if bad else self._value(st, quotes, "mid")
        if value_mid is not None and value_mid > 0:
            st.last_mark_ps, st.last_mark_at = value_mid, now.isoformat()  # bounded live exits start here
        if bad and st.id not in self._bad_marks:
            self._bad_marks.add(st.id)
            self._j("options.mark_rejected", structure_id=st.id, problems=bad)
        elif not bad:
            self._bad_marks.discard(st.id)
        spot = None
        short_call = next((lg for lg in st.legs if lg.side == "sell" and lg.type == "call"), None)
        extrinsic = None
        exdiv, exdiv_known = None, True
        if short_call is not None:
            spot, _ = await self._spot_now(st.underlying, now)
            q = quotes.get(short_call.symbol)
            if spot is not None and q is not None and q.mid is not None:
                extrinsic = q.mid - max(spot - short_call.strike, 0.0)
            if self._ex_dividend is None:
                exdiv_known = False
            else:
                try:
                    exdiv = await _maybe(self._ex_dividend(st.underlying))
                except Exception:
                    exdiv_known = False
        broken = False
        if st.dir is not None:
            try:
                el = await _maybe(self.gate.is_entry_eligible(st.underlying, max(now, self._now())))
                # only a fresh, healthy opposite view breaks the thesis; stale or
                # unhealthy research never closes a position (price and time exits still run)
                reasons = " ".join(str(r) for r in (getattr(el, "reasons", ()) or ())).lower()
                trusted = getattr(el, "generated_at", None) is not None and not any(
                    w in reasons for w in ("stale", "health", "unavailable", "missing", "invalid", "insufficient"))
                broken = trusted and breaks_thesis(st.dir, getattr(el, "direction", None))
            except Exception:
                broken = False
        x = ExitInputs(
            strategy=st.strat, qty=st.qty, entry_debit=st.entry_debit or 0.0, width=st.width,
            value_now=value_mid, trading_days_left=days_left, thesis_broken=broken,
            short_call_strike=short_call.strike if short_call else None, short_call_extrinsic=extrinsic,
            spot=spot, ex_dividend=exdiv, ex_dividend_known=exdiv_known, next_session=self._next_session_date(today),
        )
        if st.source == "adopted" and (days_left is None or days_left <= s.exit_trading_days_before_expiry):
            return ExitReason.ADOPTED_EXPIRY
        return exit_reason(x, s)

    @staticmethod
    def _value(st: Structure, quotes: dict[str, ContractQuote], how: str) -> float | None:
        """Per-share value of closing the structure now: 'mid' or 'natural' (sell longs at bid, buy shorts at ask)."""
        total = 0.0
        for lg in st.legs:
            q = quotes.get(lg.symbol)
            if q is None:
                return None
            if how == "mid":
                px = q.mid
                if px is None:
                    # a worthless long can have bid 0: value it at 0
                    if lg.side == "buy" and (q.bid or 0) == 0 and q.ask is not None:
                        px = 0.0
                    else:
                        return None
            else:
                px = (q.bid or 0.0) if lg.side == "buy" else q.ask
                if px is None:
                    return None
            total += lg.sign * lg.ratio * px
        return round(total, 4)

    def _close_body(self, st: Structure, limit: float) -> dict:
        """Always a limit order: Alpaca rejects option market orders when there is no quote
        ("please reenter with a limit order", live 25 Nov 2026). `limit` is the closing
        value per share: + we receive, - we pay."""
        cid = st.close_client_id
        if len(st.legs) == 1:
            lg = st.legs[0]
            side = "sell" if lg.side == "buy" else "buy"
            px = limit if lg.side == "buy" else -limit  # sell at >= px / buy back at <= px
            return {"symbol": lg.symbol, "side": side, "qty": str(st.qty * lg.ratio), "type": "limit",
                    "limit_price": f"{max(px, 0.01):.2f}", "time_in_force": "day",
                    "position_intent": lg.close_intent, "client_order_id": cid}
        # mleg: positive = debit, negative = credit. A closing credit is sent negative.
        return {
            "order_class": "mleg", "qty": str(st.qty), "time_in_force": "day", "client_order_id": cid,
            "type": "limit", "limit_price": f"{(-limit) + 0.0:.2f}",
            "legs": [{"symbol": lg.symbol, "side": "sell" if lg.side == "buy" else "buy",
                      "ratio_qty": str(lg.ratio), "position_intent": lg.close_intent} for lg in st.legs],
        }

    @staticmethod
    def _never_pays(st: Structure) -> bool:
        """Closing a long-only structure or a debit vertical can never require paying."""
        if all(lg.side == "buy" for lg in st.legs):
            return True
        # a debit vertical only while both legs are still there (a repair leaves a lone short)
        return (st.strat.value in ("bull_call_spread", "bear_put_spread") and len(st.legs) == 2
                and {lg.side for lg in st.legs} == {"buy", "sell"})

    def _quote_limit(self, st: Structure, quotes: dict, frac: float) -> tuple[float | None, Any, Any]:
        """(limit, natural, mid) from option quotes; None if they can't price the close."""
        natural = self._value(st, quotes, "natural")
        mid = self._value(st, quotes, "mid")
        if natural is None or mid is None:
            return None, natural, mid
        px = mid - max(mid - natural, 0.0) * frac
        limit = math.floor(round(px * 100, 6)) / 100
        if self._never_pays(st):
            floor_px = 0.01 if len(st.legs) == 1 else 0.0
            if limit <= floor_px:
                return None, natural, mid  # no real bid: price from intrinsic instead
        return limit, natural, mid

    def _close_quote_bad(self, q: ContractQuote | None, now: datetime) -> bool:
        """Missing, crossed or stale quotes can't price a close (a zero bid on a long can)."""
        if q is None or q.ask is None or q.ask <= 0:
            return True
        if q.bid is not None and q.ask < q.bid:
            return True
        return q.quote_at is not None and (now - q.quote_at).total_seconds() > self.settings.max_quote_age_s

    def _close_session_reset(self, st: Structure, today: date) -> None:
        if st.close_session != today.isoformat():
            st.close_session = today.isoformat()
            st.close_tries_session = 0
            st.close_retry_after = None
            st.close_zero_form = None

    async def _close_alert_once(self, st: Structure, severity: str, title: str, body: str) -> None:
        """One alert per structure per session, durable across restarts."""
        key = f"opt-close-{st.id}-{st.close_session}"
        seen = self.meta.setdefault("close_alerted", [])
        if key in seen:
            return
        seen.append(key)
        del seen[:-200]
        self._save()
        await self._alert(severity, title, body, key=key)

    async def _close_try_failed(self, st: Structure, now: datetime, why: str, info: dict[str, Any],
                                loud: bool = True) -> None:
        """Count an unfilled or rejected close try: back off, and stop after the session cap.
        Alerts once per session: at the first failure when `loud`, else when the cap is hit."""
        s = self.settings
        st.close_tries_session += 1
        n = st.close_tries_session
        steps = s.close_backoff_minutes or (15,)
        st.close_retry_after = (now + timedelta(minutes=steps[min(n - 1, len(steps) - 1)])).isoformat()
        deep = bool(info.get("deep_otm"))
        done = n >= s.close_max_tries_per_session or st.close_zero_form == "stopped"
        detail = (f"{why}. Legs {self._legs_summary(st)}, qty {st.qty}, spot {info.get('spot')}, "
                  f"net intrinsic {info.get('intrinsic')}, limit tried {info.get('limit')}. ")
        if done:
            st.close_retry_after = None
            st.note(f"close tries used up this session ({n}): "
                    + ("deep out of the money, left to expire" if deep else "manual close needed"))
            self._j("options.close_stopped", structure_id=st.id, underlying=st.underlying, tries=n,
                    deep_otm=deep, **{k: v for k, v in info.items() if k != "deep_otm"})
        self._save()
        if not (done or loud):
            return
        if deep:
            await self._close_alert_once(
                st, "info", f"Options left to expire: {st.underlying}",
                detail + f"Deep out of the money: at most {s.close_max_tries_per_session} limit tries this "
                "session, never at market and never paying; otherwise it expires worthless.")
        else:
            await self._close_alert_once(
                st, "critical", f"Options close not filled: {st.underlying}",
                detail + f"Retrying with back-off, at most {s.close_max_tries_per_session} tries this "
                "session, never at market. Close manually if it must not reach expiry.")

    # ------------------------------------------------------------ real-money bounded exits
    # Lead ruling: on a live account no exit goes out as an unbounded market order. A
    # structure that can cost money to close is capped at its maximum value; one that
    # only receives walks a short ladder from the last trusted mark to the minimum tick.
    def _live_money(self) -> bool:
        """Exits must be bounded: a live account (unknown counts as live), or a broker
        whose capabilities say it takes no market option orders (IBKR)."""
        caps = getattr(self.broker, "capabilities", None)
        if caps is not None and getattr(caps, "market_orders_for_options", True) is False:
            return True
        return getattr(self.broker, "is_paper", None) is not True

    async def _bounded_exit_prices(self, st: Structure, now: datetime) -> tuple[list[float], str]:
        """Signed close values (+ receive, - pay) for a live exit that would otherwise go at market."""
        from stock_agent.options_exec import close_value_floor

        floor = close_value_floor(st.legs) if len(st.legs) > 1 else None
        if floor is not None and floor < 0:
            return [math.ceil(floor * 100 - 1e-6) / 100], f"capped at a {-floor:.2f} debit"
        try:
            quotes = await self._quotes([lg.symbol for lg in st.legs])
        except BrokerError as e:
            if e.uncertain or e.kind == "auth":
                raise
            quotes = {}
        src, mark = "minimum tick", None
        if all(not mark_problem(quotes.get(lg.symbol), now, self.settings) for lg in st.legs):
            mark = self._value(st, quotes, "mid")
            if mark is not None and mark > 0:
                st.last_mark_ps, st.last_mark_at, src = mark, now.isoformat(), "live mid"
        if (mark is None or mark <= 0) and st.last_mark_ps:
            mark, src = st.last_mark_ps, f"last trusted mark ({st.last_mark_at})"
        if mark is None or mark <= 0.01:
            return [0.01], "minimum tick"
        rungs = sorted({max(0.01, math.floor(mark * f * 100 + 1e-6) / 100) for f in (1.0, 2 / 3, 1 / 3, 0.0)},
                       reverse=True)
        return rungs, f"ladder from {src} {mark:.2f} to 0.01"

    async def _bounded_exit_used(self, st: Structure, reason: ExitReason, how: str) -> None:
        st.note(f"live exit bounded instead of market: {how}")
        self._j("options.exit_bounded", structure_id=st.id, underlying=st.underlying, reason=reason.value, how=how)
        await self._alert("warning", f"Options exit bounded: {st.underlying}",
                          f"{st.id} {reason.value}: no market order on a live account; {how}",
                          key=f"opt-exit-bounded-{st.id}-{st.close_attempts}")

    async def _bounded_exit_unfilled(self, st: Structure, reason: ExitReason, how: str, status: str) -> None:
        st.note(f"bounded live exit not filled ({status})")
        self._j("options.exit_bounded_unfilled", structure_id=st.id, underlying=st.underlying,
                reason=reason.value, how=how, status=status)
        await self._alert("critical", f"Options exit not filled: {st.underlying}",
                          f"{st.id} {reason.value}: bounded exit ({how}) not filled ({status}); "
                          "resubmitting every monitor pass", key=f"opt-exit-bounded-unfilled-{st.id}")

    async def _close(self, st: Structure, reason: ExitReason, now: datetime) -> str:
        """Close a structure with limit orders only: rungs from mid towards the natural
        price, the natural price when urgent, and, when the option quotes are unusable on an
        expiry-driven or repair exit, a limit from the underlying's intrinsic value. Unfilled
        or rejected tries back off (1, 2, 4, 8, 15 min) up to a per-session cap, with one alert."""
        s = self.settings
        today = self._today(now)
        self._close_session_reset(st, today)
        if st.close_zero_form == "stopped" or st.close_tries_session >= s.close_max_tries_per_session:
            return "close tries used up this session"
        if st.close_retry_after and now < (_parse_ts(st.close_retry_after) or now):
            return "backing off"
        days_left = self._trading_days(today, st.expiry_date)
        urgent = reason is ExitReason.REPAIR or (
            reason in _EXPIRY_DRIVEN and (days_left is None or days_left <= 1 or st.close_attempts >= 2))
        if urgent or st.close_attempts >= 3:
            fracs = [1.0]
        elif st.close_attempts == 0:
            fracs = [s.limit_slippage_frac, 0.6, 1.0]
        else:
            fracs = [1.0]
        fallback = StructState.REPAIR if reason is ExitReason.REPAIR else StructState.OPEN
        may_fallback = reason in _EXPIRY_DRIVEN or reason is ExitReason.REPAIR
        status = "not sent"
        info: dict[str, Any] = {}
        rung = 0
        qty0 = st.qty
        for frac in fracs:
            if rung:
                ok, _ = await self._gate("exit")
                if not ok:
                    break
            try:
                quotes = await self._quotes([lg.symbol for lg in st.legs])
            except BrokerError as e:
                if e.uncertain or e.kind == "auth":
                    raise
                quotes = {}
            stale = any(self._close_quote_bad(quotes.get(lg.symbol), now) for lg in st.legs)
            limit, natural, mid = (None, None, None) if stale else self._quote_limit(st, quotes, frac)
            info = {"limit": limit, "natural": natural, "mid": mid, "source": "quotes"}
            if limit is None:
                if not may_fallback:
                    st.note("close skipped: no usable quote")
                    self._save()
                    return "no usable quote"
                spot, why = await self._spot_now(st.underlying, now)
                if spot is None:
                    info = {"limit": None, "spot": None, "source": "none"}
                    st.note(f"close not sent: no usable option quote and no underlying quote ({why})")
                    await self._close_try_failed(st, now, f"No usable quote for {st.underlying} ({why})", info)
                    return "no usable quote"
                fb = fallback_close_limit(
                    st.legs, spot, haircut=s.close_noquote_haircut, cushion_pct=s.close_short_cushion_pct,
                    cushion_min=s.close_short_cushion_min, deep_otm_pct=s.close_deep_otm_pct,
                    debit_vertical=self._never_pays(st) and len(st.legs) > 1)
                limit = fb.credit
                info = {"limit": limit, "spot": spot, "intrinsic": fb.intrinsic, "deep_otm": fb.deep_otm,
                        "source": "intrinsic"}
                if limit == 0 and len(st.legs) > 1 and st.close_zero_form == "credit_0.01":
                    limit = 0.01  # a 0.00 net limit was rejected once: the 0.01-credit form, once
                    info["limit"] = limit
            res = await self._send_close(st, reason, now, limit, rung, info, fallback, quotes=quotes)
            rung += 1
            if res[0] == "rejected":
                # a 0.00 net limit may not be accepted (UNVERIFIED): try a 0.01 credit once, then stop
                if info.get("source") == "intrinsic" and len(st.legs) > 1 and limit == 0 \
                        and st.close_zero_form is None:
                    st.close_zero_form = "credit_0.01"
                    info = {**info, "limit": 0.01}
                    res = await self._send_close(st, reason, now, 0.01, rung, info, fallback, quotes=quotes)
                    rung += 1
                    if res[0] == "rejected":
                        st.close_zero_form = "stopped"
                if res[0] == "rejected":
                    st.close_attempts += 1
                    await self._close_try_failed(st, now, f"Options close rejected: {res[1]}", info)
                    return f"rejected: {res[1]}"
            status = res[1]
            if st.st is StructState.CLOSED:
                return status
            if info.get("source") == "intrinsic":
                break  # no quotes to walk a ladder on: one intrinsic try per pass
        st.close_attempts += 1
        if st.st is not StructState.CLOSED and status != "not sent" and st.qty >= qty0:
            # a partial fill is progress, not a failed try
            await self._close_try_failed(st, now, f"Options close not filled ({status})", info, loud=may_fallback)
        self._save()
        return status

    async def _send_close(self, st: Structure, reason: ExitReason, now: datetime, limit: float, rung: int,
                          info: dict[str, Any], fallback: StructState, *, quotes: dict | None = None
                          ) -> tuple[str, str]:
        """One limit close order: ('rejected', message) or ('done', order status)."""
        st.close_client_id = _cid("close", st.id, st.close_attempts * 10 + rung)
        if st.open_client_id and st.open_client_id in st.order_quotes:
            # a desk-opened debit family (DEFECT-A-03): the exit records its own quote and
            # grade like V2 so R6 can score it; legacy book structures stay NULL (ruling 3)
            quotes = quotes or {}
            st.order_quotes[st.close_client_id] = self._leg_quotes(quotes, st.legs)
            exit_grade = weakest(  # the exit's own per-quote grades (OPRA realtime when entitled)
                getattr(quotes.get(lg.symbol), "grade", None) or QuoteGrade.UNAVAILABLE for lg in st.legs)
            st.order_grades[st.close_client_id] = (QuoteGrade.INDICATIVE if exit_grade is QuoteGrade.UNAVAILABLE
                                                   else exit_grade).value
        st.exit_reason = reason.value
        st.state = StructState.CLOSING.value
        self._save()  # write-ahead
        self._j("options.exit_submitted", structure_id=st.id, underlying=st.underlying, reason=reason.value,
                attempt=st.close_attempts, rung=rung, limit_credit=limit, natural=info.get("natural"),
                mid=info.get("mid"), price_source=info.get("source"), spot=info.get("spot"))
        try:
            order = await self.broker.submit_raw_order(self._close_body(st, limit))
        except BrokerError as e:
            if e.uncertain:
                self._save()
                raise
            st.state = fallback.value
            st.note(f"close rejected: {e.message}")
            self._save()
            return "rejected", e.message
        st.close_order_id = order.id
        self._save()
        order = await self._wait_or_cancel(order)
        self._apply_close_order(st, order, now, fallback_state=fallback, count_attempt=False)
        await self._prove_leg_fills(st, order)
        self._save()
        await self._flush_closed(now)
        return "done", order.status


    def _apply_close_order(self, st: Structure, order: BrokerOrder, now: datetime,
                           fallback_state: StructState | None = None, count_attempt: bool = True) -> None:
        st.close_order_id = order.id
        filled, credit = self._net_fill(order, st.legs, closing=True)
        if filled > 0 and (st.reservation is not None or self.is_v2(st)):
            self._note_leg_fills(st, order, "close")
        if order.status == _FILLED and filled >= st.qty:
            st.exit_credit = credit
            st.closed_at = now.isoformat()
            st.state = StructState.CLOSED.value
            if credit is not None and st.entry_debit is not None:
                st.realized_pnl = st.final_pnl(credit)
                self._record_result(st, now)
            else:
                st.note("fill prices missing; P&L not recorded")
            self._j("options.closed", structure_id=st.id, underlying=st.underlying, strategy=st.strategy,
                    reason=st.exit_reason, entry_debit=st.entry_debit, exit_credit=st.exit_credit,
                    realized_pnl=st.realized_pnl, qty=st.qty, thesis_id=st.thesis_id,
                    held_days=(now - (_parse_ts(st.opened_at) or now)).days)
            self._closed_queue.append(st.id)
            return
        if filled > 0:
            # part of the structures closed: keep the rest open with the same entry debit
            st.close_part(filled, credit)
            st.note(f"closing order {order.status}: {filled} closed, {st.qty} left")
        if count_attempt:
            st.close_attempts += 1
        st.state = (fallback_state or StructState.OPEN).value

    # ======================================================== B3 normalise
    async def close_short_call(self, contract: str) -> CloseResult:
        """Buy back one short call (used by broker_execution's first-run normalise
        before it trims the shares). Marketable limit at the ask; one wait; cancel
        and confirm if not filled. Raises OptionsError if the outcome is unknown."""
        now = self._now()
        occ = parse_occ(contract)
        if occ is None or occ.type != "call":
            return CloseResult(False, 0, None, None, "refused", "not a call contract")
        async with self._lock:
            self._ensure_loaded()
            pos = await self.broker.get_position(contract)
            if pos is None or not pos.is_short:
                return CloseResult(False, 0, None, None, "no_position", "no short position in this contract")
            qty = int(round(abs(pos.qty)))
            ok, why = await self._gate("exit")
            if not ok:
                return CloseResult(False, 0, None, None, "market_closed", why)
            quotes = await self._quotes([contract])
            q = quotes.get(contract)
            limit = q.ask if q is not None and q.ask and not self._close_quote_bad(q, now) else None
            if limit is None:
                # never at market (Alpaca rejects it without a quote): intrinsic plus a cushion
                spot, why = await self._spot_now(occ.underlying, now)
                if spot is None:
                    return CloseResult(False, 0, None, None, "refused",
                                       f"no usable option quote and no underlying quote ({why})")
                s = self.settings
                limit = max(math.ceil(round((max(spot - occ.strike, 0.0)
                                             + max(s.close_short_cushion_min, s.close_short_cushion_pct * spot))
                                            * 100, 6)) / 100, 0.01)
            cid = _cid("bsc", f"{contract}-{self._today(now).isoformat()}", int(self.meta.get("bsc_attempts", 0)))
            self.meta["bsc_attempts"] = int(self.meta.get("bsc_attempts", 0)) + 1
            self._save()
            body = {"symbol": contract, "side": "buy", "qty": str(qty), "time_in_force": "day",
                    "position_intent": "buy_to_close", "client_order_id": cid}
            body.update(type="limit", limit_price=f"{limit:.2f}")
            self._j("options.exit_submitted", contract=contract, reason="normalise_short_call", qty=qty, limit=limit)
            try:
                order = await self.broker.submit_raw_order(body)
            except BrokerError as e:
                if e.uncertain:
                    raise OptionsError(f"buy to close {contract}: outcome unknown ({e})") from e
                await self._rejected(contract, "buy", qty, e.message, f"Options buy-to-close rejected: {contract}",
                                     key=f"opt-bsc-{contract}")
                return CloseResult(False, 0, None, None, "rejected", e.message)
            try:
                order = await self._wait_or_cancel(order)
            except OptionsError:
                raise
            filled = int(round(order.filled_qty or 0))
            done = order.status == _FILLED and filled >= qty
            # the short call may belong to a book structure (adopted): mark it
            for st in self.live():
                if [lg.symbol for lg in st.legs] == [contract] and done:
                    st.state = StructState.CLOSED.value
                    st.exit_reason = "normalise"
                    st.closed_at = now.isoformat()
                    st.exit_credit = -(order.filled_avg_price or 0.0)
                    if st.entry_debit is not None and order.filled_avg_price is not None:
                        st.realized_pnl = st.final_pnl(st.exit_credit)
                    self._closed_queue.append(st.id)
            self._save()
            self._j("options.closed", contract=contract, reason="normalise_short_call", filled_qty=filled,
                    avg_price=order.filled_avg_price, status=order.status)
            await self._flush_closed(now)
            return CloseResult(done, filled, order.filled_avg_price, order.id, order.status,
                               "" if done else f"order ended {order.status}")

    # ================================================================ reporting
    def brief_lines(self, now: datetime | None = None) -> list[str]:
        now = now or self._now()
        lines = [f"Options: mode {self.mode.value}, {len(self.live())} live structure(s), "
                 f"max loss committed {self.open_max_loss():.0f}"]
        blocker = self.open_blocker()
        if blocker and self.mode.may_open:
            lines.append(f"Options entries blocked: {blocker}")
        if self._desk_on() and self._desk is not None and self._desk.prepare is not None:
            lines.append("Desk P&L history starts at inception; earlier gains and losses are not included.")
        if self.last_desk_stress is not None and self._desk_on():
            lines.append(self.last_desk_stress.line())
        for st in self.live():
            lines.append(f"- {st.underlying} {st.strategy} x{st.qty} exp {st.expiry} [{st.state}]"
                         + (f" debit {st.entry_debit:.2f}" if st.entry_debit is not None else ""))
        today = self._today(now).isoformat()
        for st in self.structures:
            if st.st is StructState.CLOSED and (st.closed_at or "")[:10] == today:
                pnl = "n/a" if st.realized_pnl is None else f"{st.realized_pnl:+.0f}"
                lines.append(f"- closed {st.underlying} {st.strategy}: {st.exit_reason}, P&L {pnl}")
        return lines


def _after_open(activity: Mapping[str, Any], opened: datetime | None) -> bool:
    """Evidence must postdate the structure: fills by their timestamp; date-only
    non-trade activities (expiry, exercise, assignment) by their date."""
    if opened is None:
        return True
    tt = activity.get("transaction_time")
    if tt:
        t = _parse_ts(tt)
        return t is not None and t >= opened
    d = str(activity.get("date") or "")[:10]
    return bool(d) and d >= opened.astimezone(timezone.utc).date().isoformat()


@dataclass
class _Pos:
    symbol: str
    qty: float
    avg_entry_price: float
