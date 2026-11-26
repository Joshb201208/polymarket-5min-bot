"""Options desk engine V2 (INTERFACES.md §9): evaluate a DeskIdea, preview a family,
manage V2 exits and refresh desk stress. Mixed into OptionsManager.

Everything here is reachable only when ``OPTIONS_ENGINE_V2`` and ``OPTIONS_DESK_ENABLED``
are both on and the manager was given ``desk=DeskHooks(...)``. The legacy scan, exit and
close paths are untouched; legacy families named by an idea run through the legacy
``_try_open`` so they keep exact parity.

Locks: pricing, chain reads and selection happen outside every lock. The final risk
check and the write-ahead reservation happen under the shared capital lock, after
re-reading the snapshot and the desk risk context; if the capital lock's generation moved
while pricing, the idea is retried later rather than trusting a stale budget. Order
submission and fill waits run outside the capital lock with the structure PENDING
(the write-ahead commitment is visible to every lane).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from stock_agent import options_live_hooks as live_hooks
from stock_agent.broker import BrokerError
from stock_agent.config import IBKR_FAMILY_MIN_OPTIONS_LEVEL
from stock_agent.options_book import Leg, StructState, Structure, new_structure_id
from stock_agent.options_exec import close_value_floor
from stock_agent.options_exits import ExitState, exit_reason_v2
from stock_agent.options_families import LEGACY_FAMILIES, Family, Role, Stage, View, family_of
from stock_agent.options_ideas import DeskIdea, IdeaSource, ProofKind, validate_idea
from stock_agent.options_native_vol import NativeVolProof
from stock_agent.options_payoff import payoff
from stock_agent.options_policy import MULTIPLIER, ContractQuote, ExitReason, breaks_thesis, mark_problem, parse_occ
from stock_agent.options_registry import REGISTRY, FamilySpec, openable
from stock_agent.options_select import (
    ChainView, Selection, SelectionRequest, SelectReject, VolInputs,
    planned_stop_loss, realtime_leg, select, selection_max_loss_cap,
)
from stock_agent.options_structs import QuoteGrade, weakest
from stock_agent.options_tables import CONDOR_ETFS, FEE_PER_CONTRACT, HARD_CAP_BPS, PROBATION_BPS, PROMOTED_BPS
from stock_agent.risk_manager import RiskControls, TradeIntent, TradeKind

if TYPE_CHECKING:  # pragma: no cover
    from stock_agent.options_manager import ScanOutcome

logger = logging.getLogger(__name__)

_OVERLAY_ROLES = frozenset({Role.HEDGE, Role.OVERLAY})
_DIRECTION_OF_VIEW = {View.BULLISH: "bullish", View.BEARISH: "bearish"}
_PERMISSION_WAIT = "waiting for IBKR permission check"
_PERMISSION_DENIED = "IBKR option permission not available for this family"


@dataclass
class DeskHooks:
    """Production seams for the desk. Every hook may be sync or async.

    context(now) -> DeskRiskContext | None   (B's context; None fails closed)
    vol(underlying, quotes, now) -> (quotes with ORATS greeks/IV, VolInputs | None)
    stage_of(family) -> Stage                 (I's override, R6 stages; default PROBATION)
    dividends(underlying) -> tuple[Dividend, ...] | None   (None = unknown, () = trusted none)
    earnings(underlying) -> (known: bool, next_date: date | None)
    condor_universe() -> frozenset[str]       (F's dated top-10 list)
    beta(underlying) -> Decimal
    mandate_active(structure) -> bool         (hedges; default True)
    monetize_allowed(structure) -> bool       (protective put: mandate permits taking the gain; default False)
    """

    context: Callable[[datetime], Any]
    vol: Callable[..., Any] | None = None
    stage_of: Callable[[Family], Stage] | None = None
    dividends: Callable[[str], Any] | None = None
    earnings: Callable[[str], Any] | None = None
    condor_universe: Callable[[], Any] | None = None
    beta: Callable[[str], Any] | None = None
    mandate_active: Callable[[Structure], Any] | None = None
    monetize_allowed: Callable[[Structure], Any] | None = None
    option_feed_grade: str = QuoteGrade.INDICATIVE.value  # Alpaca feed grade unless the account proves realtime
    quote_delay_s: int = 0  # only for a verified delayed feed
    # With prepare configured, context is synchronous and receives the exact reconciled
    # snapshot used in the risk verdict, plus the immutable pre-fetched option marks.
    prepare: Callable[..., Any] | None = None
    alpaca_option_feed: Callable[[], str] | None = None
    alpaca_opra_denied: Callable[[], None] | None = None
    ibkr_policy: Callable[[datetime], Any] | None = None  # B's observed current-session authority, never guessed


# R10: stock credit verticals only; a release on or before this many sessions out is refused
_R10_FAMILIES = (Family.PUT_CREDIT_SPREAD, Family.CALL_CREDIT_SPREAD)
R10_MIN_SESSIONS = 7

# exits that must happen even without a usable quote (market fallback, urgent on retry)
_DEADLINE_EXITS = (ExitReason.TIME_EXIT, ExitReason.EX_DIVIDEND, ExitReason.SHORT_EXTRINSIC, ExitReason.DTE_EXIT,
                   ExitReason.EVENT_EXIT)


async def _maybe(x: Any) -> Any:
    return await x if inspect.isawaitable(x) else x


def _d(x: float) -> Decimal:
    return Decimal(str(round(x, 2)))


def _proved_xsp_leg(row: Mapping[str, Any], underlier_id: int | None) -> bool:
    occ = parse_occ(str(row.get("symbol", "")))
    if occ is None or occ.underlying != "XSP":
        return False
    return (
        row.get("trading_class") == "XSP" and row.get("under_sec_type") == "IND"
        and type(row.get("under_con_id")) is int and row["under_con_id"] == underlier_id
        and row.get("exercise_style") == "european" and row.get("settlement") == "cash"
        and row.get("multiplier") in (100, "100") and row.get("pm_settled") is True
        and row.get("real_expiration_date") in (occ.expiry, occ.expiry.isoformat(), occ.expiry.strftime("%Y%m%d"))
    )


@dataclass(frozen=True)
class DeskStressReadout:
    at: datetime
    reason: str
    reasons: tuple[str, ...]

    @property
    def breached(self) -> bool:
        return bool(self.reasons)

    def line(self) -> str:
        if not self.reasons:
            return "Options desk stress: within limits"
        return "Options desk stress: over limit or unavailable (" + ", ".join(self.reasons) + "); only stress-reducing hedges may open"


class DeskEngineMixin:
    """Requires the OptionsManager attributes it is mixed into."""

    _desk: DeskHooks | None
    last_desk_stress: DeskStressReadout | None

    # ------------------------------------------------------------ gates
    def _desk_on(self) -> bool:
        s = self.settings  # type: ignore[attr-defined]
        return bool(s.engine_v2 and s.desk_enabled and self._desk is not None)

    def _capability(self, name: str) -> Any:
        return getattr(getattr(self.broker, "capabilities", None), name, None)  # type: ignore[attr-defined]

    async def _option_permission_block(self, family: Family, *, body: dict[str, Any] | None = None) -> str | None:
        if not self._capability("option_permission_probe"):
            return None
        level = IBKR_FAMILY_MIN_OPTIONS_LEVEL.get(family.value)
        if level is None:
            return _PERMISSION_DENIED
        check = getattr(self.broker, "option_open_permission", None)  # type: ignore[attr-defined]
        if check is None:
            return _PERMISSION_WAIT
        try:
            status = await _maybe(check(family.value, minimum_level=level, body=body))
        except (BrokerError, TimeoutError):
            return _PERMISSION_WAIT
        if status == "permitted":
            return None
        return _PERMISSION_DENIED if status == "denied" else _PERMISSION_WAIT

    async def _broker_fee(self, sym: str, now: datetime) -> Decimal | None:
        getter = getattr(self.broker, "option_fee_bound", None)  # type: ignore[attr-defined]
        if getter is None:
            return None
        try:
            fee = await _maybe(getter(sym, now=now))
        except BrokerError:
            return None
        floor = self._capability("min_commission_per_option_leg")
        if isinstance(fee, Decimal) and fee.is_finite() and fee > 0 and (floor is None or fee >= floor):
            return fee
        return None

    async def _broker_policy(self, now: datetime) -> Any:
        hook = self._desk.ibkr_policy if self._desk is not None else None
        return await _maybe(hook(now)) if hook is not None else None

    def _priced_legs_fresh(self, sel: Selection, quotes: Mapping[str, ContractQuote] | None,
                           now: datetime) -> bool:
        epoch = getattr(self.broker, "connection_generation", None)  # type: ignore[attr-defined]
        return bool(quotes and all(
            lg.symbol in quotes and quotes[lg.symbol].connection_epoch == epoch
            and realtime_leg(quotes[lg.symbol], now, self.settings.max_quote_age_s)  # type: ignore[attr-defined]
            for lg in sel.legs
        ))

    def _stage(self, f: Family) -> Stage:
        hook = self._desk.stage_of if self._desk else None
        if hook is None:
            return Stage.PROBATION  # R6: every new family starts on probation
        try:
            return Stage(hook(f))
        except Exception:
            return Stage.PAUSED

    # ------------------------------------------------------------ chain
    async def _desk_chain(self, sym: str, spec: FamilySpec, spot: float, spot_at: datetime,
                          now: datetime, *, native: NativeVolProof | None = None) -> ChainView | None:
        rule = spec.selection
        today = self._today(now)  # type: ignore[attr-defined]
        lo = rule.event_min_dte if rule and rule.event_min_dte is not None else (rule.min_dte if rule else 0)
        hi = rule.max_dte if rule else 60
        contracts = await self.broker.get_option_contracts(  # type: ignore[attr-defined]
            sym, expiration_gte=today + timedelta(days=lo), expiration_lte=today + timedelta(days=hi),
            strike_gte=round(spot * 0.80, 2), strike_lte=round(spot * 1.20, 2))
        contracts = [x for x in contracts if x.get("tradable", True) and x.get("symbol")]
        if not contracts:
            return None
        chosen = {x["symbol"]: x for x in contracts}
        quotes = await self._quotes(sorted(chosen), chosen)  # type: ignore[attr-defined]
        vol: VolInputs | None = None
        if self._desk and self._desk.vol is not None and not native:
            try:
                quotes, vol = await _maybe(self._desk.vol(sym, quotes, now))
            except Exception as e:  # ORATS unavailable: credit families reject on needs_greeks
                # a programming error (TypeError etc.) must be visible, not just a needs_greeks reject;
                # only the exception type is recorded, never provider text
                logger.warning("desk vol overlay unavailable for %s: %s", sym, type(e).__name__)
                self._j("options.desk_vol_unavailable", underlying=sym,  # type: ignore[attr-defined]
                        error_class=type(e).__name__)
        verified = (frozenset(key for key, row in chosen.items() if _proved_xsp_leg(row, native.underlier_id))
                    if sym == "XSP" and native is not None else frozenset())
        return ChainView(sym, spot, spot_at, today, dict(quotes), vol, verified)

    def _held_shares(self, snap: Any, sym: str) -> int:
        try:
            h = snap.holding(sym)
        except Exception:
            return 0
        if h is None:
            return 0
        try:
            avail = getattr(h, "qty_available", None)
            return int(Decimal(str(h.qty if avail is None else avail)))  # 0 available stays 0
        except Exception:
            return 0

    def _lot_shares(self, snap: Any, sym: str, position_id: str | None) -> int:
        """Shares of the exact linked lot; a different same-symbol lot never counts."""
        if not position_id:
            return 0
        try:
            h = snap.holding(sym)
        except Exception:
            return 0
        meta = getattr(h, "meta", None) if h is not None else None
        if meta is None or getattr(meta, "position_id", None) != position_id:
            return 0
        return self._held_shares(snap, sym)

    # ------------------------------------------------------------ preview
    async def preview(self, underlying: str, family: Family | str, view: View | str, *,
                      now: datetime | None = None, idea: DeskIdea | None = None) -> Selection | SelectReject:
        """Price a family on the live chain. No locks, no orders, no reservation.

        With ``idea`` the preview uses exactly the inputs ``evaluate_idea`` would: the
        long-vol track and event move, the linked lot's shares and F's dated universe."""
        now = now or self._now()  # type: ignore[attr-defined]
        f, v = Family(family), View(view)
        sym = underlying.upper()
        if (why := self._native_entry_error(idea, f, sym, now)) is not None:
            return SelectReject(f, sym, "native_authority_required", why)
        if why := await self._option_permission_block(f):
            code = "option_permission_waiting" if why == _PERMISSION_WAIT else "option_permission_denied"
            return SelectReject(f, sym, code, why)
        spot, why = await self._spot_now(sym, now)  # type: ignore[attr-defined]
        if spot is None:
            return SelectReject(f, sym, "no_spot", why)
        chain = await self._desk_chain(sym, REGISTRY[f], spot, self._spot_at[sym], now,  # type: ignore[attr-defined]
                                       native=idea.proof.native_vol if idea is not None else None)
        if chain is None:
            return SelectReject(f, sym, "no_expiry", "no listed contracts")
        snap = await _maybe(self._snapshot()) if idea is not None else None  # type: ignore[attr-defined]
        pricing_at = self._now() if self._capability("real_commissions") else now  # type: ignore[attr-defined]
        policy = await self._broker_policy(pricing_at) if self._capability("real_commissions") else None
        if self._capability("real_commissions") and policy is None:
            return SelectReject(f, sym, "risk_tier_unavailable", "no verified session-start risk profile")
        kw = await self._selection_inputs(idea, f, sym, snap, now=pricing_at, policy=policy)
        if idea is not None:
            kw["conviction"] = idea.proof.effective_conviction
        return select(self._request(f, v, chain, pricing_at, **kw))

    async def _selection_inputs(self, idea: DeskIdea | None, f: Family, sym: str, snap: Any, *,
                                now: datetime | None = None, policy: Any = None) -> dict[str, Any]:
        """The idea-dependent selection inputs, shared by preview and the open path."""
        now = now if now is not None else self._now()  # type: ignore[attr-defined]
        kw: dict[str, Any] = {}
        if self._capability("real_commissions"):
            fee = await self._broker_fee(sym, now)
            epoch = getattr(self.broker, "connection_generation", None)  # type: ignore[attr-defined]
            kw.update(realtime_only=True, fee_per_leg=fee, connection_epoch=epoch)
            if policy is not None:
                kw["max_friction_fraction"] = (
                    policy.condor_friction_max if f is Family.IRON_CONDOR and sym == "XSP" else policy.friction_max
                )
        hooks = self._desk
        if hooks is not None and hooks.condor_universe is not None:
            try:
                kw["condor_universe"] = frozenset(await _maybe(hooks.condor_universe()))
            except Exception:
                kw["condor_universe"] = None
        if idea is None:
            return kw
        proof = idea.proof
        native = proof.native_vol
        if native is not None:
            kw.update(greeks_authority="ibkr_model", expiry_before=native.expiry_before)
            if sym == "XSP":
                kw["cash_settled_index"] = sym
        if f in (Family.LONG_STRADDLE, Family.LONG_STRANGLE):
            kw["track"] = "event" if proof.kind == ProofKind.EVENT_VOL else "cheap"
            if proof.event_at is not None:
                kw["event_date"] = self._today(proof.event_at)  # type: ignore[attr-defined]
            kw["event_move"] = self._fresh_event_move(idea, now)
            if proof.kind is ProofKind.VOL_CHEAP:
                kw["require_matched_forecast"] = True
                if native is None:
                    kw["vol_forecast"] = self._fresh_vol_forecast(idea, now)
                else:
                    kw["rv30_proxy"] = native.rv30
        if f is Family.PROTECTIVE_PUT and snap is not None:
            kw["protected_shares"] = self._lot_shares(snap, sym, proof.position_id)
        return kw

    @staticmethod
    def _fresh_event_move(idea: DeskIdea, now: datetime) -> float | None:
        if idea.proof.kind is not ProofKind.EVENT_VOL:
            return None
        try:
            h = float(idea.meta["event_move"])
            history_at, implied_at, expiry = (
                datetime.fromisoformat(idea.meta[key])
                for key in ("event_move_asof", "event_implied_asof", "event_move_expires_at")
            )
            if (not math.isfinite(h) or not 0 < h <= 1
                    or not all(t.utcoffset() is not None for t in (history_at, implied_at, expiry))
                    or not max(history_at, implied_at) <= idea.proof.asof <= now < expiry
                    or not expiry <= min(idea.proof.expires_at, idea.expires_at)):
                return None
            return h
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _fresh_vol_forecast(idea: DeskIdea, now: datetime) -> float | None:
        if idea.proof.kind is not ProofKind.VOL_CHEAP:
            return None
        try:
            forecast = float(idea.meta["vol_forecast"])
            asof = datetime.fromisoformat(idea.meta["vol_forecast_asof"])
            expiry = datetime.fromisoformat(idea.meta["vol_forecast_expires_at"])
            if (not math.isfinite(forecast) or not 0 < forecast <= 5
                    or asof.utcoffset() is None or expiry.utcoffset() is None
                    or not asof <= idea.proof.asof <= now < expiry
                    or not expiry <= min(idea.proof.expires_at, idea.expires_at, asof + timedelta(days=1))):
                return None
            return forecast
        except (KeyError, TypeError, ValueError, OverflowError):
            return None

    def _long_vol_input_error(self, idea: DeskIdea, now: datetime) -> str | None:
        if idea.proof.native_vol is not None:
            return None
        if idea.proof.kind is ProofKind.EVENT_VOL and self._fresh_event_move(idea, now) is None:
            return "event_move_unavailable"
        if idea.proof.kind is ProofKind.VOL_CHEAP and self._fresh_vol_forecast(idea, now) is None:
            return "vol_forecast_unavailable"
        return None

    def _native_entry_error(self, idea: DeskIdea | None, family: Family, sym: str, now: datetime) -> str | None:
        native = idea.proof.native_vol if idea is not None else None
        native_cap = self._capability("native_vol_history")
        credit = family in _R10_FAMILIES or family is Family.IRON_CONDOR
        if native_cap and credit and (sym in CONDOR_ETFS or family is Family.IRON_CONDOR and sym != "XSP"):
            return "benchmark credit requires verified cash-settled XSP"
        if native_cap and sym == "XSP" and (not credit or native is None):
            return "XSP requires independently verified index credit authority"
        if native is None:
            return None
        if not native_cap or not self._capability("real_commissions") or native.symbol != sym or not native.allows(family, now):
            return "native volatility authority missing or expired"
        if (native.connection_epoch is None
                or native.connection_epoch != getattr(self.broker, "connection_generation", None)):  # type: ignore[attr-defined]
            return "native volatility authority is from an unreconciled connection"
        if native.official_macro_through is not None:
            sessions = self._calendar_days(self._today(now), native.official_macro_through)  # type: ignore[attr-defined]
            if sessions is None or sessions < (7 if credit else 12):
                return "official macro coverage is incomplete"
        release = native.expiry_before
        if release is not None:
            sessions = self._calendar_days(self._today(now), release)  # type: ignore[attr-defined]
            if sessions is None or sessions <= (9 if credit else 12):
                return "native issuer release is too close"
        return None

    def _request(self, f: Family, v: View, chain: ChainView, now: datetime, **kw: Any) -> SelectionRequest:
        return SelectionRequest(f, v, chain, now, self.settings,  # type: ignore[attr-defined]
                                self._calendar_days, **kw)  # type: ignore[attr-defined]

    # ------------------------------------------------------------ evaluate
    _SCANNER_IDEA_SOURCES = frozenset({IdeaSource.ORATS_SCAN, IdeaSource.RESCAN})

    @staticmethod
    def _blocked_reason_code_and_detail(reason: str) -> tuple[str, str]:
        raw = str(reason or "").strip()
        if raw.startswith("risk: "):
            parts = [p.strip() for p in raw[6:].split(";") if p.strip()]
            head = parts[0] if parts else "risk_gate"
            tail = "; ".join(parts[1:]) if len(parts) > 1 else ""
            return head, tail
        if raw.startswith("select: "):
            return raw[8:].strip() or "select_reject", ""
        if raw == "structure count limit":
            return "desk_structure_count", ""
        if raw == "max loss per lot above the hard cap":
            return "max_loss_cap", ""
        if raw.startswith("already holds a "):
            return "underlying_role_conflict", raw
        if raw.startswith("desk stress over limit"):
            return "desk_stress_index", raw
        if raw == "no openable family for this idea":
            return "family_paused_or_cut", ""
        if raw.startswith("earnings: "):
            return "desk_earnings_window", raw
        return raw or "risk_gate", ""

    async def _notify_blocked_idea(self, idea: DeskIdea, family: str, reason: str, now: datetime) -> None:
        if not reason or reason in {
            "opened", "open order still working", "idea deadline passed", _PERMISSION_WAIT, _PERMISSION_DENIED,
        }:
            return
        if reason.startswith("market gate:"):
            return
        code, detail = self._blocked_reason_code_and_detail(reason)
        await self._notify(  # type: ignore[attr-defined]
            "alert_blocked_option_idea",
            underlying=idea.underlying.upper(),
            family=family,
            reason_code=code,
            detail=detail,
            scanner_only=idea.source in self._SCANNER_IDEA_SOURCES,
            session_date=self._today(now),  # type: ignore[attr-defined]
        )

    async def evaluate_idea(self, idea: DeskIdea, *, deadline: datetime) -> ScanOutcome:
        from stock_agent.options_manager import ScanOutcome

        sym = idea.underlying.upper()
        if not self._desk_on():
            return ScanOutcome(sym, None, "options desk disabled", final=False)
        now = self._now()  # type: ignore[attr-defined]
        if getattr(self.broker, "writable", not self._capability("real_commissions")) is not True:  # type: ignore[attr-defined]
            return ScanOutcome(sym, None, "broker is read-only", final=False)
        if now >= deadline:
            return ScanOutcome(sym, None, "idea deadline passed", final=False)
        why = validate_idea(idea, now)
        if why:
            return ScanOutcome(sym, None, f"idea: {why}")
        fam_default = (
            idea.family_hint.value
            if idea.family_hint is not None
            else (idea.proof.families[0].value if idea.proof.families else "long_call")
        )
        allowed = openable(self.settings, stage_of=self._stage)  # type: ignore[attr-defined]
        wanted = [f for f in dict.fromkeys(((idea.family_hint,) if idea.family_hint else ()) + idea.proof.families)
                  if f in allowed]
        if not wanted:
            out = ScanOutcome(sym, None, "no openable family for this idea")
            await self._notify_blocked_idea(idea, fam_default, out.reason, now)
            return out
        async with self._lock:  # type: ignore[attr-defined]
            self._ensure_loaded()  # type: ignore[attr-defined]
            blocker = self.open_blocker()  # type: ignore[attr-defined]
            if blocker:
                out = ScanOutcome(sym, None, blocker, final=False)
                await self._notify_blocked_idea(idea, wanted[0].value, out.reason, now)
                return out
            ok, gate_why = await self._gate("entry")  # type: ignore[attr-defined]
            if not ok:
                return ScanOutcome(sym, None, f"market gate: {gate_why}", final=False)
            last: ScanOutcome | None = None
            last_family = wanted[0].value
            for f in wanted:
                if self._now() >= deadline:  # type: ignore[attr-defined]
                    return ScanOutcome(sym, None, "idea deadline passed", final=False)
                # legacy families too: one admission path (quote grade, R3/stress, source cap)
                last_family = f.value
                last = await self._desk_open(idea, f, deadline)
                if last.opened:
                    return last
            assert last is not None
            await self._notify_blocked_idea(idea, last_family, last.reason, self._now())  # type: ignore[attr-defined]
            return last

    def _role_conflict(self, sym: str, role: Role) -> str | None:
        """R4: per underlying at most one overlay plus one directional/vol/income structure."""
        overlay = role in _OVERLAY_ROLES
        for st in self.live():  # type: ignore[attr-defined]
            if st.underlying != sym:
                continue
            f = family_of(st.strategy, st.family)
            r = REGISTRY[f].role if f is not None else Role.DIRECTIONAL
            if (r in _OVERLAY_ROLES) == overlay:
                return f"already holds a {'overlay' if overlay else 'directional/vol'} structure on {sym}"
        return None

    def _lots(self, spec: FamilySpec, sel: Selection, stage: Stage, equity: float, idea: DeskIdea) -> int:
        if (stage is not Stage.ACTIVE or sel.grade is not QuoteGrade.REALTIME
                or idea.source in (IdeaSource.UW_FLOW,)):
            return 1  # R2/R3 probation: one lot
        per = sel.payoff.max_loss
        if per <= 0:
            return 0
        bps = min(PROMOTED_BPS.get(spec.family, PROBATION_BPS), HARD_CAP_BPS)
        return max(int(equity * bps / 10_000 // per), 1) if per <= equity * HARD_CAP_BPS / 10_000 else 0

    async def _desk_open(self, idea: DeskIdea, f: Family, deadline: datetime) -> ScanOutcome:
        from stock_agent.options_desk_risk import stress_legs_from
        from stock_agent.options_manager import ScanOutcome, _cid

        hooks = self._desk
        assert hooks is not None
        spec = REGISTRY[f]
        sym = idea.underlying.upper()
        now = self._now()  # type: ignore[attr-defined]
        conflict = self._role_conflict(sym, spec.role)
        if conflict:
            return ScanOutcome(sym, None, conflict)
        if why := self._native_entry_error(idea, f, sym, now):
            return ScanOutcome(sym, None, why, final=False)
        probe = self._credit_probe_state(f)
        if probe == "latched":
            return ScanOutcome(sym, None, "credit families paused: mleg credit-sign probe latched", final=False)
        if len(self.live()) >= self.settings.max_open_structures:  # type: ignore[attr-defined]
            return ScanOutcome(sym, None, "structure count limit")
        lock = self._capital_lock  # type: ignore[attr-defined]
        generation = getattr(lock, "generation", None)
        spot, why = await self._spot_now(sym, now)  # type: ignore[attr-defined]
        if spot is None:
            return ScanOutcome(sym, None, f"underlying {why}", final=False)
        account = await self.broker.get_account()  # type: ignore[attr-defined]
        native_permission = bool(self._capability("option_permission_probe"))
        if native_permission:
            if why := await self._option_permission_block(f):
                return ScanOutcome(sym, None, why, final=False)
        else:
            level = account.options_trading_level
            if level is None or level < spec.min_options_level:
                return ScanOutcome(sym, None, f"options level {level} below {spec.min_options_level}", final=False)
        equity = float(account.equity)
        stage = self._stage(f)
        probation = stage is not Stage.ACTIVE
        bps = PROBATION_BPS if probation else min(PROMOTED_BPS.get(f, PROBATION_BPS), HARD_CAP_BPS)
        snap = await _maybe(self._snapshot())  # type: ignore[attr-defined]
        native = idea.proof.native_vol
        chain = await self._desk_chain(sym, spec, spot, self._spot_at[sym], now,  # type: ignore[attr-defined]
                                       native=native)
        if chain is None:
            return ScanOutcome(sym, None, "no listed contracts in the window")
        # The quote observation clock is sampled after the chain request; a
        # freshly received snapshot can legitimately follow the start of a scan.
        pricing_at = self._now() if self._capability("real_commissions") else now  # type: ignore[attr-defined]
        policy = await self._broker_policy(pricing_at) if self._capability("real_commissions") else None
        if self._capability("real_commissions") and policy is None:
            return ScanOutcome(sym, None, "no verified session-start option risk profile", final=False)
        kw = await self._selection_inputs(idea, f, sym, snap, now=pricing_at, policy=policy)
        broker_fee = kw.get("fee_per_leg")
        shares = int(kw.get("protected_shares", 0))
        ratios = (1,) * spec.legs
        # Preview uses the current verified account equity and anchored tier;
        # B independently uses the lower of reconciled and session-start NLV.
        budget = equity * bps / 10_000
        if policy is not None:
            budget = equity * float(policy.xsp_trade if native is not None and sym == "XSP" else policy.other_trade)
        cap = selection_max_loss_cap(budget, ratios,
                                     fee_per_contract=float(broker_fee) if broker_fee is not None else FEE_PER_CONTRACT)
        sel = select(self._request(
            f, idea.proof.view, chain, pricing_at, conviction=idea.proof.effective_conviction, max_loss_cap=cap, **kw))
        if isinstance(sel, SelectReject):
            return ScanOutcome(sym, None, f"select: {sel.reason}")
        if self._now() >= deadline:  # type: ignore[attr-defined]
            return ScanOutcome(sym, None, "idea deadline passed", final=False)
        lots = 1 if native is not None else self._lots(spec, sel, stage, equity, idea)
        if probe == "pending" or native is not None:
            lots = min(lots, 1)  # first live mleg credit order is the one-lot probe
        if lots < 1:
            return ScanOutcome(sym, None, "max loss per lot above the hard cap")
        dividends = None
        if hooks.dividends is not None:
            try:
                dividends = await _maybe(hooks.dividends(sym))
            except Exception:
                dividends = None
        earnings_known, spanning = False, False
        cal_next: date | None = None
        if native is not None and sym == "XSP":
            earnings_known = True  # index macro proof; not an issuer earnings lookup
        elif hooks.earnings is not None:
            try:
                earnings_known, cal_next = await _maybe(hooks.earnings(sym))
                spanning = bool(earnings_known and cal_next is not None and cal_next <= sel.expiry)
            except Exception:
                earnings_known, spanning, cal_next = False, False, None
        r10: dict[str, Any] | None = None
        if native is not None and sym != "XSP" and (
            native.expiry_before is not None and native.expiry_before <= sel.expiry
            or cal_next is not None and cal_next < (native.expiry_before or date.max)
        ):
            return ScanOutcome(sym, None, "native issuer release conflicts with repricing", final=False)
        if f in _R10_FAMILIES and native is None:
            r10, why = self._r10_admission(idea, sel, now, earnings_known, cal_next)
            if why:
                return ScanOutcome(sym, None, why)
            if r10 is not None:
                spanning = True  # expiry overlap stays visible: stress, reporting, earnings budget
        beta = Decimal(1)
        if hooks.beta is not None:
            try:
                beta = Decimal(str(await _maybe(hooks.beta(sym))))
            except Exception:
                beta = Decimal(1)
        try:
            stress = stress_legs_from(sel, chain, lots=lots, dividends=dividends, beta=beta,
                                      quote_delay_s=hooks.quote_delay_s)
        except ValueError as e:
            return ScanOutcome(sym, None, f"stress legs: {e}", final=False)
        sid = new_structure_id()
        contracts = sum(lg.ratio for lg in sel.legs) * lots
        fee = 2 * broker_fee * contracts if broker_fee is not None else _d(FEE_PER_CONTRACT * contracts)
        planned_loss = None
        friction_ratio = None
        if broker_fee is not None:
            planned_loss = planned_stop_loss(sel, lots, fee, settings=self.settings)  # type: ignore[attr-defined]
            if planned_loss is None:
                return ScanOutcome(sym, None, "policy stop absent or structurally unexecutable", final=False)
            if f not in LEGACY_FAMILIES:
                if sel.target_profit_usd is None or sel.target_profit_usd <= 0:
                    return ScanOutcome(sym, None, "no gross target to assess entry friction", final=False)
                spread_cost = sum(
                    (Decimal(str(chain.quotes[lg.symbol].ask)) - Decimal(str(chain.quotes[lg.symbol].bid)))
                    * lg.ratio * MULTIPLIER * lots for lg in sel.legs
                )
                friction_ratio = (spread_cost + fee) / (Decimal(str(sel.target_profit_usd)) * lots)

        def intent_for(rung: float, reservation: Any = None) -> TradeIntent:
            fee_evidence = {} if broker_fee is None else {
                "option_planned_stop_loss": (
                    planned_loss if reservation is None else
                    planned_stop_loss(sel, lots, fee, rung=rung, settings=self.settings)  # type: ignore[attr-defined]
                ),
                "option_friction_ratio": friction_ratio,
            }
            return TradeIntent(
                kind=TradeKind.OPTION_OPEN, symbol=sym, qty=Decimal(lots), fee=fee,
                raw_conviction=idea.proof.effective_conviction, effective_conviction=idea.proof.effective_conviction,
                option_max_loss=_d(sel.payoff.max_loss * lots),
                option_cash_debit=_d(max(rung, 0.0) * MULTIPLIER * lots),
                option_net_premium=_d(rung * MULTIPLIER * lots),
                option_worst_net_premium=_d(sel.ladder_ps[-1] * MULTIPLIER * lots),
                option_risk_reservation=reservation,
                option_family=f.value, option_stage=stage.value if stage in (Stage.PROBATION, Stage.ACTIVE) else None,
                option_quote_grade=sel.grade.value, option_first_expiry=sel.expiry,
                option_earnings_spanning=spanning, option_underlying=sym, option_legs=tuple(sel.legs),
                option_stress_legs=stress, option_earnings_known=earnings_known, option_entry_proof=idea.proof,
                option_dividend_event_known=bool(dividends), option_idea_source=idea.source.value,
                option_earnings_date=None if r10 is None else r10["date"],
                option_earnings_session_distance=None if r10 is None else r10["sessions"],
                option_event_exit_at=None if r10 is None else r10["cutoff"],
                structure_id=sid, signal_at=idea.proof.asof, quote_at=self._spot_at[sym],  # type: ignore[attr-defined]
                analysis_price=Decimal(str(spot)),
                **fee_evidence,
            )

        intent = intent_for(sel.ladder_ps[0])
        # S12 reconcile-before-trade: a fresh broker read inside this same locked evaluation
        # (manager lock held, nothing reserved or sent yet); any unknown position vetoes.
        veto = await self._reconcile_before_open_locked(sym, now=self._now())  # type: ignore[attr-defined]
        if veto:
            return ScanOutcome(sym, None, veto, final=False)
        if native_permission:
            permission_at = self._now()  # type: ignore[attr-defined]
            if not self._priced_legs_fresh(sel, chain.quotes, permission_at):
                return ScanOutcome(sym, None, "realtime option leg evidence expired", final=False)
            if deadline <= permission_at:
                return ScanOutcome(sym, None, "idea deadline passed", final=False)
            # A clean WhatIf is not permission proof. This is a second, negative-only
            # check of the attested family, using the current one-lot LMT package.
            probe_body = self._open_body_for(sel.legs, 1, sel.ladder_ps[0], _cid("open", sid))  # type: ignore[attr-defined]
            try:
                async with asyncio.timeout(min(5, (deadline - permission_at).total_seconds())):
                    why = await self._option_permission_block(f, body=probe_body)
            except TimeoutError:
                why = _PERMISSION_WAIT
            if why:
                return ScanOutcome(sym, None, why, final=False)
        prepared, err = await self._prepare_desk_risk()
        if err:
            return ScanOutcome(sym, None, err, final=False)
        async with self._capital_lock_cm():  # type: ignore[attr-defined]
            if generation is not None and getattr(lock, "generation", None) != generation:
                return ScanOutcome(sym, None, "capital changed while pricing", final=False)
            if self._stage(f) is not stage:  # R6 telemetry moved the family (PAUSE/CUT) while pricing
                return ScanOutcome(sym, None, "family stage changed while pricing", final=False)
            # every option open is judged against the whole current book, stocks included
            if idea.source == IdeaSource.UW_FLOW and (lots != 1 or bps > PROBATION_BPS and probation):
                return ScanOutcome(sym, None, "flow-sourced ideas open one probation lot only")
            verdict, err = await self._desk_verdict(intent, exclude=None, prepared=prepared)
            if err:
                return ScanOutcome(sym, None, err, final=False)
            if not verdict.ok:
                return ScanOutcome(sym, None, "risk: " + "; ".join(verdict.reasons))
            stress_now = self.last_desk_stress
            if stress_now is not None and stress_now.breached and spec.role not in _OVERLAY_ROLES:
                return ScanOutcome(sym, None, "desk stress over limit: only stress-reducing hedges open")
            risk = verdict.option_order_risk
            if risk is None:
                return ScanOutcome(sym, None, "risk verdict carried no reservation", final=False)
            ok, gate_why = await self._gate("entry")  # type: ignore[attr-defined]
            if not ok:
                return ScanOutcome(sym, None, f"market gate: {gate_why}", final=False)
            now_at_reserve = self._now()  # type: ignore[attr-defined]
            if native_permission and now_at_reserve >= deadline:
                return ScanOutcome(sym, None, "idea deadline passed", final=False)
            if broker_fee is not None and not self._priced_legs_fresh(sel, chain.quotes, now_at_reserve):
                return ScanOutcome(sym, None, "realtime option leg evidence expired", final=False)
            if r10 is not None and self._today(now_at_reserve) >= self._today(r10["cutoff"]):  # type: ignore[attr-defined]
                return ScanOutcome(sym, None, "earnings cutoff reached before reserve", final=False)
            if long_vol_error := self._long_vol_input_error(idea, now_at_reserve):
                return ScanOutcome(sym, None, long_vol_error, final=False)
            if why := self._native_entry_error(idea, f, sym, now_at_reserve):
                return ScanOutcome(sym, None, why, final=False)
            st = self._v2_structure(sid, idea, spec, sel, lots, stage, risk, now, shares=shares)
            if planned_loss is not None:
                st.entry_greeks["planned_stop_loss_usd"] = str(planned_loss)
            if r10 is not None:
                st.earnings_date = r10["date"].isoformat()
                st.earnings_cutoff_at = r10["cutoff"].astimezone(timezone.utc).isoformat()
                st.earnings_session_distance = r10["sessions"]
            for note in risk.notes:
                st.note(note)
            st.open_client_id = _cid("open", st.id)
            self.structures.append(st)  # type: ignore[attr-defined]
            self._save()  # type: ignore[attr-defined]
        st.order_quotes[st.open_client_id] = self._leg_quotes(chain.quotes, sel.legs)
        st.order_grades[st.open_client_id] = sel.grade.value
        self._save()  # type: ignore[attr-defined]
        return await self._v2_submit(st, sel, intent_for, risk, idea=idea,
                                     broker_fee=broker_fee, priced_legs=chain.quotes)

    # ------------------------------------------------------------ R10 earnings
    def _session_close_before(self, d: date) -> datetime | None:
        """The last regular close strictly before NY date ``d`` (broker calendar, half-days
        honoured). None when the calendar does not cover it."""
        try:
            prev = self.calendar.previous_session(d)  # type: ignore[attr-defined]
        except Exception:
            return None
        close = getattr(prev, "closes_at", None) if prev is not None else None  # market_calendar.Session
        return close if isinstance(close, datetime) and close.utcoffset() is not None else None

    def _r10_admission(self, idea: DeskIdea, sel: Selection, now: datetime, known: bool,
                       cal_next: date | None) -> tuple[dict[str, Any] | None, str | None]:
        """R10 (lead ruling): a stock credit vertical may carry an expiry past earnings only if
        the earliest plausible release (earlier of F's nomination and the fresh calendar;
        unknown time of day = before that day's open) is after the seventh NY session from
        entry, and the structure is forced out at the last regular close before it.

        Returns (None, None) when the expiry does not span a release, (facts, None) when it
        spans admissibly, and (None, reason) to refuse. Unknown evidence refuses."""
        if not known:
            return None, "earnings: calendar unknown"
        meta = idea.meta or {}
        dates: list[date] = [] if cal_next is None else [cal_next]
        raw = meta.get("credit_earnings_date")
        if raw not in (None, ""):
            try:
                dates.append(date.fromisoformat(str(raw)))
            except ValueError:
                return None, "earnings: nominated release date malformed"
        if not dates:
            return None, None  # trusted: no release scheduled
        release = min(dates)
        if release > sel.expiry:
            return None, None
        today = self._today(now)  # type: ignore[attr-defined]
        if release <= today:
            return None, "earnings: release on or before entry"
        sessions = self._calendar_days(today, release)  # type: ignore[attr-defined]
        if sessions is None:
            return None, "earnings: session distance unknown"
        if sessions <= R10_MIN_SESSIONS:
            return None, f"earnings: release {sessions} sessions out (needs > {R10_MIN_SESSIONS})"
        if idea.proof.predicates.get("ex_earnings_iv_pair") is not True:
            return None, "earnings: rich-vol proof lacks the ex-earnings IV pair"
        cutoff = self._session_close_before(release)
        if cutoff is None:
            return None, "earnings: pre-release close unknown"
        nominated = meta.get("credit_event_exit_at")
        if nominated not in (None, ""):
            if raw in (None, ""):
                return None, "earnings: nominated exit time without a nominated date"
            try:
                n = datetime.fromisoformat(str(nominated).replace("Z", "+00:00"))
            except ValueError:
                return None, "earnings: nominated exit time malformed"
            if n.utcoffset() is None:
                return None, "earnings: nominated exit time has no timezone"
            if n != cutoff:  # F's close and the broker calendar must agree exactly
                return None, "earnings: nominated exit time is not the pre-release close"
        if cutoff <= now:
            return None, "earnings: pre-release close already passed"
        return {"date": release, "sessions": sessions, "cutoff": cutoff}, None

    async def _r10_deadline(self, st: Structure, now: datetime, known: bool, nxt: date | None) -> bool:
        """Revise the persisted cutoff (earlier only) and say whether the exit is due: from
        the start of the cutoff session's NY day; a breach is surfaced at once."""
        if not st.earnings_date and not st.earnings_cutoff_at:
            return False
        try:
            stored = date.fromisoformat(st.earnings_date or "")
            cutoff = datetime.fromisoformat(st.earnings_cutoff_at or "")
        except ValueError:
            return True  # one half missing or unreadable: malformed, close
        if cutoff.utcoffset() is None:
            return True
        if known and nxt is not None and nxt < stored:
            new_cut = self._session_close_before(nxt)
            st.note(f"earnings revised earlier: {stored.isoformat()} -> {nxt.isoformat()}")
            self._j("options.earnings_cutoff_revised", structure_id=st.id,  # type: ignore[attr-defined]
                    previous=stored.isoformat(), release=nxt.isoformat(),
                    cutoff=None if new_cut is None else new_cut.isoformat())
            st.earnings_date = nxt.isoformat()
            if new_cut is None:
                st.earnings_cutoff_at = None  # date-only is malformed: urgent on every later cycle/restart
                self._save()  # type: ignore[attr-defined]
                return True  # cannot place the new cutoff: close now
            if new_cut < cutoff:
                cutoff = new_cut
                st.earnings_cutoff_at = cutoff.astimezone(timezone.utc).isoformat()
            self._save()  # type: ignore[attr-defined]
        if now >= cutoff:
            await self._alert("critical", f"Options earnings cutoff breached: {st.underlying}",  # type: ignore[attr-defined]
                              f"{st.family} {st.id} is still open after its pre-earnings close "
                              f"({cutoff.isoformat()}); closing now.", key=f"opt-r10-breach-{st.id}")
            return True
        return self._today(now) >= self._today(cutoff)  # type: ignore[attr-defined]

    async def _r10_inflight_due(self, now: datetime) -> list[Structure]:
        """R10 deadlines for every live structure, whatever its state and whatever the
        market gate says: a breach alerts at once (pre-open, restart, working order).
        Returns the PENDING/CLOSING structures whose exit is due, for the caller to resolve
        once the market is open. Only the persisted cutoff is used, never live feeds."""
        due: list[Structure] = []
        for st in list(self.structures):  # type: ignore[attr-defined]
            if not (st.earnings_cutoff_at or st.earnings_date) or not st.st.live:
                continue
            known, nxt = False, None
            if self._desk is not None and self._desk.earnings is not None:
                try:
                    known, nxt = await _maybe(self._desk.earnings(st.underlying))
                except Exception:
                    known, nxt = False, None
            if await self._r10_deadline(st, now, known, nxt) and st.st in (StructState.PENDING, StructState.CLOSING):
                due.append(st)
        return due

    async def _r10_resolve_working(self, st: Structure, now: datetime, out: Any) -> None:
        """A working open or close past its R10 exit day: cancel it, and only once the
        broker confirms it terminal apply what filled and close what is held. An
        unconfirmed cancel sends nothing more (never two live orders)."""
        working = st.open_order_id if st.st is StructState.PENDING else st.close_order_id
        cid = st.open_client_id if st.st is StructState.PENDING else st.close_client_id
        try:
            order = (await self.broker.get_order(working) if working  # type: ignore[attr-defined]
                     else await self.broker.get_order_by_client_id(cid or ""))  # type: ignore[attr-defined]
            if order is None:
                return  # reconcile owns a vanished order
            if not order.is_terminal:
                await self.broker.cancel_order(order.id)  # type: ignore[attr-defined]
                s = self.settings  # type: ignore[attr-defined]
                order = await self.broker.wait_terminal(order.id, timeout_s=30, poll_s=s.fill_poll_seconds)  # type: ignore[attr-defined]
        except BrokerError as e:
            await self._alert("critical", f"Options earnings cutoff: cancel failed: {st.underlying}", str(e),  # type: ignore[attr-defined]
                              key=f"opt-r10-cancel-{st.id}")
            return
        if not order.is_terminal:
            st.note("R10: working order cancel not yet confirmed; no new order")
            return
        if st.st is StructState.PENDING:
            held_before = st.opened_at is not None and st.qty > 0
            prev_qty = st.qty
            self._apply_open_order(st, order)  # type: ignore[attr-defined]
            if st.st is StructState.VOID and held_before:
                st.qty, st.state = prev_qty, StructState.OPEN.value  # the earlier lot is still held
        else:
            self._apply_close_order(st, order, now, fallback_state=StructState.OPEN)  # type: ignore[attr-defined]
        await self._prove_leg_fills(st, order)
        self._save()  # type: ignore[attr-defined]
        if st.st is StructState.OPEN:
            st.close_attempts = max(st.close_attempts, 1)  # deadline exit: urgent, capped
            res = await self._close_v2(st, ExitReason.EVENT_EXIT, now)
            out.exits.append((st.id, ExitReason.EVENT_EXIT.value, res))

    async def _prepare_desk_risk(self, *, exclude: str | None = None) -> tuple[Any, str | None]:
        hooks = self._desk
        assert hooks is not None
        if hooks.prepare is None:
            return None, None
        try:
            return await _maybe(hooks.prepare(self._now(), exclude=exclude)), None  # type: ignore[attr-defined]
        except Exception as e:
            return None, f"desk marks unavailable: {type(e).__name__}"

    async def _desk_verdict(self, intent: TradeIntent, exclude: str | None, *, prepared: Any = None) -> tuple[Any, str | None]:
        hooks = self._desk
        assert hooks is not None
        try:
            controls = await _maybe(self._risk_controls())  # type: ignore[attr-defined]
            if hooks.prepare is None:
                context = await _maybe(hooks.context(self._now()))  # type: ignore[attr-defined]
            snap = await _maybe(self._snapshot())  # type: ignore[attr-defined]
            risk_now = self._now()  # type: ignore[attr-defined]
            if hooks.prepare is not None:
                context = hooks.context(risk_now, snapshot=snap, prepared=prepared, exclude=exclude)
            commitments = tuple(c for c in self.commitments() if c.structure_id != exclude)  # type: ignore[attr-defined]
            full = RiskControls(
                pause_new_buys=getattr(controls, "pause_new_buys", False),
                drawdown=getattr(controls, "drawdown", RiskControls().drawdown),
                option_commitments=commitments, options_desk=context,
            )
            verdict = self.risk.evaluate_trade(snap, intent, now=risk_now, controls=full)  # type: ignore[attr-defined]
            if hooks.prepare is not None and verdict.ok:
                reasons = tuple(self.risk.desk_stress_status(snap, controls=full, now=risk_now))  # type: ignore[attr-defined]
                self.last_desk_stress = DeskStressReadout(risk_now, "option_entry_recheck", reasons)
                # Only B's hedge families can pass a breached baseline. Their
                # directional benefit is independently proved by evaluate_trade.
                if reasons and intent.option_family not in (Family.PROTECTIVE_PUT, Family.INDEX_PUT_HEDGE):
                    return None, "desk stress over limit: only stress-reducing hedges open"
            return verdict, None
        except BrokerError:
            raise
        except Exception as e:
            return None, f"risk check unavailable: {e}"

    def _v2_structure(self, sid: str, idea: DeskIdea, spec: FamilySpec, sel: Selection, lots: int,
                      stage: Stage, risk: Any, now: datetime, *, shares: int = 0) -> Structure:
        po = sel.payoff
        source = {IdeaSource.NEWS: "news", IdeaSource.EQUITY_RESEARCH: "research"}.get(idea.source, "scan")
        greeks: dict[str, Any] = {"spot": sel.spot, "mid_net": sel.mid_ps, "natural_net": sel.natural_ps}
        greeks.update(sel.greeks)
        if idea.proof.event_at is not None:
            greeks["event_at"] = idea.proof.event_at.isoformat()
        width = None
        if len(sel.legs) == 2 and sel.legs[0].type == sel.legs[1].type:
            width = round(abs(sel.legs[0].strike - sel.legs[1].strike), 2)  # verticals: legacy exits read it
        link = None
        if spec.family is Family.PROTECTIVE_PUT and idea.proof.position_id:
            link = {"role": "protects", "position_id": idea.proof.position_id, "shares": shares}
        return Structure(
            id=sid, underlying=sel.underlying, strategy=spec.family.value,
            direction=_DIRECTION_OF_VIEW.get(idea.proof.view), qty=lots, expiry=sel.expiry.isoformat(),
            legs=[Leg(lg.symbol, lg.side, lg.type, lg.strike, lg.expiry.isoformat(), lg.ratio) for lg in sel.legs],
            state=StructState.PENDING.value, source=source, thesis_id=idea.proof.thesis_id,
            conviction=idea.proof.effective_conviction, story_id=idea.story_id, opened_at=now.isoformat(),
            width=width, max_loss=float(risk.max_loss), certified_max_loss=float(risk.max_loss),
            equity_link=link, limit_debit=sel.ladder_ps[0], entry_greeks=greeks,
            family=spec.family.value, view=idea.proof.view.value, role=spec.role.value,
            max_profit=None if po.max_profit is None else round(po.max_profit * lots, 2),
            breakevens=list(po.breakevens), bp_reserved=float(risk.options_bp_reserved),
            quote_grade=sel.grade.value, stage_at_entry=stage.value, idea_id=idea.idea_id,
            idea_source=idea.source.value, policy_version=spec.policy_version,
            reservation={"cash": float(risk.cash_reserved), "options_bp": float(risk.options_bp_reserved),
                         "maintenance": float(risk.maintenance_reserved)},
        )

    async def _v2_submit(self, st: Structure, sel: Selection, intent_for: Callable[..., TradeIntent],
                         risk: Any, *, idea: DeskIdea, broker_fee: Decimal | None = None,
                         priced_legs: Mapping[str, ContractQuote] | None = None) -> ScanOutcome:
        from stock_agent.options_manager import ScanOutcome, _cid

        self._j("options.open_submitted", structure_id=st.id, underlying=st.underlying,  # type: ignore[attr-defined]
                strategy=st.strategy, family=st.family, qty=st.qty, expiry=st.expiry,
                legs=[lg.symbol for lg in st.legs], ladder=list(sel.ladder_ps), max_loss=st.max_loss,
                idea_id=st.idea_id, idea_source=st.idea_source, quote_grade=st.quote_grade)
        order = None
        for attempt, limit in enumerate(sel.ladder_ps):
            if attempt:
                ok, _ = await self._gate("entry")  # type: ignore[attr-defined]
                if not ok:
                    break
                # every reprice is re-judged against the original authoritative reservation,
                # with this package excluded from the projection (its old order is terminal)
                prepared, prefetch_error = await self._prepare_desk_risk(exclude=st.id)
                async with self._capital_lock_cm():  # type: ignore[attr-defined]
                    verdict, err = (None, prefetch_error) if prefetch_error else await self._desk_verdict(
                        intent_for(limit, risk), exclude=st.id, prepared=prepared,
                    )
                    fam = family_of(st.strategy, st.family)
                    if fam is not None and self._stage(fam).value != (st.stage_at_entry or Stage.PROBATION.value):
                        err = "family stage changed while repricing"  # R6 PAUSE/CUT landed mid-ladder
                    if broker_fee is not None and not self._priced_legs_fresh(
                        sel, priced_legs, self._now(),  # type: ignore[attr-defined]
                    ):
                        err = "realtime option leg evidence expired"
                    if err or not verdict.ok:
                        st.state = StructState.VOID.value
                        st.note("reprice refused: " + (err or "; ".join(verdict.reasons)))
                        self._save()  # type: ignore[attr-defined]
                        break
                    prev = st.order_quotes.get(st.open_client_id or "", {})
                    st.open_client_id = _cid("open", st.id, attempt)
                    st.order_quotes[st.open_client_id] = prev  # same priced chain, re-laddered
                    st.order_grades[st.open_client_id] = st.quote_grade or QuoteGrade.INDICATIVE.value
                    st.state = StructState.PENDING.value
                    self._save()  # type: ignore[attr-defined]
            if long_vol_error := self._long_vol_input_error(idea, self._now()):  # type: ignore[attr-defined]
                st.state = StructState.VOID.value
                st.note(long_vol_error)
                self._save()  # type: ignore[attr-defined]
                return ScanOutcome(st.underlying, None, long_vol_error, final=False)
            if broker_fee is not None:
                checked_fee = await self._broker_fee(st.underlying, self._now())  # type: ignore[attr-defined]
                check_at = self._now()  # type: ignore[attr-defined]
                why = None
                if issue := self._native_entry_error(idea, sel.family, st.underlying, check_at):
                    why = issue
                elif checked_fee is None or checked_fee > broker_fee:
                    why = "broker option fee bound unavailable or increased"
                elif not self._priced_legs_fresh(sel, priced_legs, check_at):
                    why = "realtime option leg evidence expired"
                if why:
                    st.state = StructState.VOID.value
                    st.note(why)
                    self._save()  # type: ignore[attr-defined]
                    return ScanOutcome(st.underlying, None, why, final=False)
            if why := await self._option_permission_block(sel.family):
                st.state = StructState.VOID.value
                st.note(why)
                self._save()  # type: ignore[attr-defined]
                return ScanOutcome(st.underlying, None, why, final=False)
            if self._capability("option_permission_probe"):
                register = getattr(self.broker, "register_option_family", None)  # type: ignore[attr-defined]
                if register is not None and st.open_client_id is not None:
                    register(st.open_client_id, sel.family.value)
            st.limit_debit = limit
            try:
                order = await self.broker.submit_raw_order(self._open_body(st, limit))  # type: ignore[attr-defined]
            except BrokerError as e:
                if e.uncertain:
                    st.note(f"open submit uncertain: {e.kind}")
                    self._save()  # type: ignore[attr-defined]
                    raise
                st.state = StructState.VOID.value
                st.note(f"open rejected: {e.message}")
                self._save()  # type: ignore[attr-defined]
                if await self._option_permission_block(sel.family) == _PERMISSION_DENIED:
                    # The adapter latches real permission rejections and owns the
                    # single actionable alert. Do not also alert on a generic reject.
                    return ScanOutcome(st.underlying, None, _PERMISSION_DENIED, final=False)
                await self._credit_probe_on_reject(st, e)
                if self.settings.exec_v2:  # type: ignore[attr-defined]
                    from stock_agent.options_exec import classify_error

                    cls = classify_error(e)
                    if not cls.alert:
                        self._j("options.open_skipped", structure_id=st.id, underlying=st.underlying,  # type: ignore[attr-defined]
                                error_class=cls.kind.value, message=e.message)
                        return ScanOutcome(st.underlying, None, f"order rejected ({cls.kind.value}): {e.message}",
                                           final=cls.final)
                await self._rejected(st, "buy", st.qty, e.message, f"Options open rejected: {st.underlying}",  # type: ignore[attr-defined]
                                     key=f"opt-open-{st.id}")
                return ScanOutcome(st.underlying, None, f"order rejected: {e.message}")
            st.open_order_id = order.id
            self._save()  # type: ignore[attr-defined]
            order = await self._wait_or_cancel(order)  # type: ignore[attr-defined]
            self._apply_open_order(st, order)  # type: ignore[attr-defined]  # applies _v2_after_fill
            self._save()  # type: ignore[attr-defined]
            await self._prove_leg_fills(st, order)
            await self._credit_probe_on_fill(st, order)
            if st.st is StructState.VOID and await self._option_permission_block(sel.family) == _PERMISSION_DENIED:
                return ScanOutcome(st.underlying, None, _PERMISSION_DENIED, final=False)
            if st.st is not StructState.VOID:
                break
        if st.st is StructState.OPEN:
            self._j("options.opened", structure_id=st.id, underlying=st.underlying,  # type: ignore[attr-defined]
                    family=st.family, qty=st.qty, net_open_ps=st.net_open_ps, max_loss=st.max_loss)
            net_ps = st.net_open_ps if st.net_open_ps is not None else st.entry_debit
            net_usd = round(net_ps * MULTIPLIER * st.qty, 2) if net_ps is not None else None
            debit_total = round(max(net_ps or 0.0, 0.0) * MULTIPLIER * st.qty, 2)
            reason_txt = str((idea.meta or {}).get("reason") or idea.proof.thesis_id or st.thesis_id or "")
            await self._notify(  # type: ignore[attr-defined]
                "send_option_structure_opened",
                underlying=st.underlying,
                strategy=st.strategy,
                family=st.family,
                structure_id=st.id,
                legs=list(st.legs),
                legs_summary=self._legs_summary(st),  # type: ignore[attr-defined]
                qty=st.qty,
                net_premium_usd=net_usd,
                debit_total=debit_total,
                max_loss=st.certified_max_loss if st.certified_max_loss is not None else (st.max_loss or 0.0),
                max_profit=st.max_profit,
                breakevens=list(st.breakevens),
                expiry=st.expiry,
                quote_grade=st.quote_grade,
                stage=st.stage_at_entry,
                conviction=idea.proof.effective_conviction,
                reason=reason_txt,
                origin=st.idea_source or idea.source.value,
                notes=list(st.notes),
                earnings_date=st.earnings_date,
                earnings_cutoff_at=st.earnings_cutoff_at,
                session_date=self._today(self._now()),  # type: ignore[attr-defined]
            )
            return ScanOutcome(st.underlying, st.id, "opened")
        if st.st is StructState.PENDING:
            return ScanOutcome(st.underlying, None, "open order still working", final=False)
        return ScanOutcome(st.underlying, None, f"not filled ({order.status if order else 'not sent'})")

    # ------------------------------------------------------------ mleg credit-sign probe
    # Alpaca's mleg credit sign is verified from the docs but not live. The first credit
    # multi-leg open is one lot; a broker rejection of it, or a fill on the wrong side of
    # zero, latches a persisted pause on credit families and alerts the owner.
    CREDIT_PROBE_KEY = "credit_probe"
    _PROBE_BENIGN = frozenset({"retryable", "uncertain", "auth", "market_hours", "buying_power", "expiry_cutoff",
                               "expiring_today_limit", "not_tradable"})

    def _credit_probe_state(self, f: Family | str | None) -> str | None:
        """None = probe does not apply; else pending | verified | latched."""
        try:
            spec = REGISTRY[Family(f)]
        except (ValueError, KeyError):
            return None
        if not (spec.credit and spec.legs > 1):
            return None
        return str(self._credit_probe_record().get("state") or "pending")

    def _probe_broker(self) -> str:
        """State key only (INTERFACES §7): each broker proves its own combo sign."""
        caps = getattr(self.broker, "capabilities", None)  # type: ignore[attr-defined]
        return str(getattr(caps, "name", None) or "alpaca")

    def _credit_probe_records(self) -> dict[str, Any]:
        raw = self.meta.get(self.CREDIT_PROBE_KEY) or {}  # type: ignore[attr-defined]
        if "state" in raw:  # pre-IBKR flat record: it was Alpaca's
            raw = {"alpaca": raw}
        return dict(raw)

    def _credit_probe_record(self) -> dict[str, Any]:
        return dict(self._credit_probe_records().get(self._probe_broker()) or {})

    def _set_credit_probe_record(self, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        recs = self._credit_probe_records()
        prev = recs.pop(self._probe_broker(), None)
        if rec is not None:
            recs[self._probe_broker()] = rec
        if recs:
            self.meta[self.CREDIT_PROBE_KEY] = recs  # type: ignore[attr-defined]
        else:
            self.meta.pop(self.CREDIT_PROBE_KEY, None)  # type: ignore[attr-defined]
        return prev

    def clear_credit_probe_latch(self, *, by: str) -> None:
        """Owner action after inspecting the broker: re-arms the one-lot probe."""
        prev = self._set_credit_probe_record(None)
        self._save()  # type: ignore[attr-defined]
        self._j("options.credit_probe_cleared", by=by, previous=prev)  # type: ignore[attr-defined]

    async def _credit_probe_latch(self, st: Structure, why: str) -> None:
        self._set_credit_probe_record({
            "state": "latched", "reason": why, "structure_id": st.id, "family": st.family,
            "at": self._now().isoformat()})  # type: ignore[attr-defined]
        self._save()  # type: ignore[attr-defined]
        self._j("options.credit_probe_latched", structure_id=st.id, family=st.family,  # type: ignore[attr-defined]
                underlying=st.underlying, reason=why)
        await self._alert("critical", "Options credit families paused",  # type: ignore[attr-defined]
                          f"{st.underlying} {st.family} probe: {why}. Credit spreads and condors stay paused "
                          "until the owner checks the broker and clears the latch.", key=f"opt-credit-probe-{st.id}")

    async def _credit_probe_on_reject(self, st: Structure, e: BrokerError) -> None:
        if self._credit_probe_state(st.family) != "pending":
            return
        from stock_agent.options_exec import classify_error

        kind = classify_error(e).kind.value
        if kind not in self._PROBE_BENIGN:
            await self._credit_probe_latch(st, f"broker rejected the probe order ({kind}): {e.message}")

    async def _credit_probe_on_fill(self, st: Structure, order: Any) -> None:
        if self._credit_probe_state(st.family) != "pending" or order is None:
            return
        from stock_agent.options_exec import read_fill
        from stock_agent.options_structs import LegSpec, to_exec_legs

        legs = to_exec_legs([LegSpec(lg.symbol, lg.side, lg.type, lg.strike, date.fromisoformat(lg.expiry), lg.ratio)
                             for lg in st.legs])
        r = read_fill(order, legs)
        if r.units <= 0:
            return  # nothing filled: the probe is still pending
        if r.net is None:
            self._j("options.credit_probe_unverified", structure_id=st.id,  # type: ignore[attr-defined]
                    reason="leg fill price missing")
            await self._alert("warning", "Options credit probe unverified",  # type: ignore[attr-defined]
                              f"{st.underlying} {st.family}: a leg fill price is missing; the probe stays pending.",
                              key=f"opt-credit-probe-unverified-{st.id}")
            return
        if r.net >= 0:
            await self._credit_probe_latch(st, f"credit order filled at net {r.net:+.4f} (paid, not received)")
            return
        self._set_credit_probe_record({"state": "verified", "structure_id": st.id, "net": r.net,
                                       "at": self._now().isoformat()})  # type: ignore[attr-defined]
        self._save()  # type: ignore[attr-defined]
        self._j("options.credit_probe_verified", structure_id=st.id, net=r.net)  # type: ignore[attr-defined]

    @staticmethod
    def _v2_after_fill(st: Structure) -> None:
        """Legacy fill handling sets max loss = debit x 100; V2 recomputes the live max loss
        from the payoff. ``certified_max_loss`` (B's admission figure) is never touched."""
        net = st.entry_debit
        if net is None:
            return
        st.net_open_ps = net
        from stock_agent.options_structs import LegSpec

        legs = [LegSpec(lg.symbol, lg.side, lg.type, lg.strike, date.fromisoformat(lg.expiry), lg.ratio)
                for lg in st.legs]
        po = payoff(legs, net)
        if po.bounded:
            st.max_loss = round(po.max_loss * st.qty, 2)
            st.max_profit = None if po.max_profit is None else round(po.max_profit * st.qty, 2)
            st.breakevens = list(po.breakevens)

    # ------------------------------------------------------------ R6 evidence
    @staticmethod
    def _leg_quotes(quotes: Any, legs: Any) -> dict[str, list[Any]]:
        """{occ: [bid, ask, quote time]} for the legs; a missing quote is simply absent
        so the ledger scores the structure NULL instead of zero slippage."""
        out: dict[str, list[Any]] = {}
        for lg in legs:
            q = quotes.get(lg.symbol) if quotes else None
            if q is None or q.quote_at is None:
                continue
            out[lg.symbol] = [q.bid, q.ask, q.quote_at.isoformat()]
        return out

    def _note_leg_fills(self, st: Structure, order: Any, purpose: str) -> None:
        """Per-leg fill evidence from a broker order record (lead R6 provenance ruling).

        Only broker timestamps count: the leg's ``filled_at``, or the parent's for an atomic
        package that is complete. A terminal order (filled, or ended with a partial fill)
        gives one ``order_record`` slice per leg at that time and the broker's average
        price; ``_prove_leg_fills`` then replaces it with the venue FILL executions when
        they reconcile. A working order, or no broker time, is ``unproved`` (unscorable)."""
        cid = order.client_order_id or (st.open_client_id if purpose == "open" else st.close_client_id) or ""
        children = list(order.legs or ())
        if not children and len(st.legs) == 1:
            children = [order]
        complete = str(order.status or "") == "filled"
        terminal = bool(getattr(order, "is_terminal", complete))
        for bo in children:
            sym = bo.symbol or (st.legs[0].symbol if len(st.legs) == 1 else "")
            qty = int(round(bo.filled_qty or 0))
            if not sym or qty <= 0 or bo.filled_avg_price is None:
                continue
            signed = qty if bo.side == "buy" else -qty
            mine = [f for f in st.leg_fills if f.get("cid") == cid and f.get("contract") == sym]
            if mine and all(f.get("proof") == "activity" for f in mine) and sum(int(f["qty"]) for f in mine) == signed:
                continue  # already proved execution by execution
            at = bo.filled_at or (order.filled_at if complete else None)
            if terminal and at is not None:
                rec = {"cid": cid, "purpose": purpose, "contract": sym, "qty": signed,
                       "price": float(bo.filled_avg_price), "at": at.isoformat(), "proof": "order_record",
                       "slice_id": "order"}
            else:
                rec = {"cid": cid, "purpose": purpose, "contract": sym, "qty": signed,
                       "price": float(bo.filled_avg_price), "at": None, "proof": "unproved", "slice_id": "cumulative"}
            st.leg_fills = [f for f in st.leg_fills if not (f.get("cid") == cid and f.get("contract") == sym)]
            st.leg_fills.append(rec)

    async def _prove_leg_fills(self, st: Structure, order: Any) -> bool:
        """For a terminal order, replace its legs' ``order_record`` / ``unproved`` records
        with the venue FILL executions (https://docs.alpaca.markets/us/docs/account-activities,
        order_id filter: https://docs.alpaca.markets/us/changelog/2026-07-29-order-id-filter-9c4bad7)
        when each leg reconciles exactly - symbol, side, order association, quantities
        summing to the broker's filled quantity. Otherwise the record stays as it was (the
        ``order_record`` fallback, or unscorable). Never fabricates a slice. Returns True
        when every leg of the order is activity-proved."""
        if order is None or not getattr(order, "is_terminal", False):
            return False
        cid = order.client_order_id or ""
        todo = {f["contract"]: f for f in st.leg_fills
                if f.get("cid") == cid and f.get("proof") in ("order_record", "unproved")}
        if not todo:
            return any(f.get("cid") == cid for f in st.leg_fills)
        ids = [i for i in dict.fromkeys([order.id, *(bo.id for bo in (order.legs or ()))]) if i]
        acts: dict[str, dict] = {}
        try:
            for oid in ids:
                for a in await self._order_fill_activities(oid):
                    if a.get("activity_type", "FILL") == "FILL" and a.get("order_id") in ids and a.get("id"):
                        acts[str(a["id"])] = a
        except Exception as e:
            self._j("options.fill_proof_unavailable", structure_id=st.id, client_order_id=cid,  # type: ignore[attr-defined]
                    error_class=type(e).__name__)
            return False
        proved = True
        for sym, rec in todo.items():
            side = "buy" if int(rec["qty"]) > 0 else "sell"
            mine = [a for a in acts.values() if a.get("symbol") == sym and a.get("side") == side]
            try:
                slices = [(str(a["id"]), float(a["qty"]), float(a["price"]),
                           datetime.fromisoformat(str(a["transaction_time"]).replace("Z", "+00:00")))
                          for a in mine]
            except (KeyError, TypeError, ValueError):
                slices = []
            total = sum(q for _, q, _, _ in slices)
            if not slices or abs(total - abs(int(rec["qty"]))) > 1e-9 or any(
                    q <= 0 or q != int(q) or t.utcoffset() is None for _, q, _, t in slices):
                proved = False
                self._j("options.fill_proof_mismatch", structure_id=st.id, client_order_id=cid,  # type: ignore[attr-defined]
                        contract=sym, activities=len(slices), fallback=rec.get("proof"))
                continue
            sign = 1 if side == "buy" else -1
            st.leg_fills = [f for f in st.leg_fills if not (f.get("cid") == cid and f.get("contract") == sym)]
            for aid, q, px, t in sorted(slices, key=lambda x: x[3]):
                st.leg_fills.append({"cid": cid, "purpose": rec["purpose"], "contract": sym, "qty": sign * int(q),
                                     "price": px, "at": t.isoformat(), "proof": "activity", "slice_id": aid})
        if proved:
            await self._record_live_fees(st, cid, ids, list(acts.values()))
        self._save()  # type: ignore[attr-defined]
        return proved

    def _fee_fx(self) -> Mapping[str, float] | None:
        fx = getattr(self, "fee_fx_to_usd", None)   # broker ExchangeRate per currency (account map)
        try:
            return fx() if callable(fx) else fx
        except Exception:
            return None

    async def _record_live_fees(self, st: Structure, cid: str, order_ids: list[str], acts: list[dict]) -> None:
        """Real-money epoch: real commissions from the fills (no-op on the Alpaca book).
        Provisional/unknown-currency orders are retried by ``retry_fill_proofs``."""
        res = live_hooks.record_fees(self.store, cid, acts, self._fee_fx())  # type: ignore[attr-defined]
        if res is None:
            return
        meta = self.meta  # type: ignore[attr-defined]
        pending: dict = meta.setdefault("fee_pending", {})
        if res.get("status") == "final":
            pending.pop(cid, None)
        else:
            pending[cid] = {"structure_id": st.id, "order_ids": order_ids}
        self._j("options.fees_recorded", structure_id=st.id, client_order_id=cid,  # type: ignore[attr-defined]
                status=res.get("status"), fees_usd=res.get("fees_usd"))
        if res.get("status") == "unknown_currency":
            alerted: list = meta.setdefault("fee_ccy_alerted", [])
            if cid not in alerted:
                alerted.append(cid)
                from stock_agent.alerts import format_unknown_fee_currency_alert

                ccy_title, ccy_body = format_unknown_fee_currency_alert(
                    st.underlying,
                    res.get("unknown_currencies") or (),
                )
                await self._alert("warning", ccy_title, ccy_body, key=f"opt-fee-ccy-{cid}")  # type: ignore[attr-defined]

    async def _order_fill_activities(self, oid: str) -> list[dict]:
        """FILL activities for one order id. FILL is a documented server-side filter, but a
        broker that rejects a filter (Alpaca answered OPXRC with "422 invalid activity type")
        must not leave fill proofs and fees pending forever: on a 422 the read repeats
        unfiltered for the same order and FILL rows are kept locally."""
        try:
            return list(await self.broker.get_activities(("FILL",), order_id=oid) or [])  # type: ignore[attr-defined]
        except BrokerError as e:
            if e.status != 422:
                raise
        raw = await self.broker.get_activities(None, order_id=oid)  # type: ignore[attr-defined]
        return [a for a in raw or [] if str(a.get("activity_type") or "").upper() == "FILL"]

    async def retry_fill_proofs(self, *, max_attempts: int = 3) -> int:
        """Report-time retry (lead ruling): re-fetch FILL activities for recorded orders
        still on the ``order_record`` fallback. Idempotent; raw broker times are kept as
        the activities state them. Returns how many orders were upgraded."""
        tries: dict[str, int] = self.__dict__.setdefault("_fill_proof_tries", {})
        upgraded = 0
        await self._apply_fill_corrections()
        await self._retry_live_fees()
        for st in list(self.structures):  # type: ignore[attr-defined]
            cids = sorted({f["cid"] for f in st.leg_fills if f.get("proof") in ("order_record", "unproved")})
            for cid in cids:
                if tries.get(cid, 0) >= max_attempts:
                    continue
                tries[cid] = tries.get(cid, 0) + 1
                try:
                    order = await self.broker.get_order_by_client_id(cid)  # type: ignore[attr-defined]
                except Exception:
                    continue
                if order is None or not order.is_terminal:
                    continue
                purpose = next(f["purpose"] for f in st.leg_fills if f.get("cid") == cid)
                self._note_leg_fills(st, order, purpose)
                if await self._prove_leg_fills(st, order):
                    upgraded += 1
        return upgraded

    async def _apply_fill_corrections(self) -> None:
        """Lead ruling 5: a corrected execution re-proves its order (and so re-records fees
        and re-scores). Matched by client order id, or by the replaced activity ids."""
        meta = self.meta  # type: ignore[attr-defined]
        seen: list = meta.setdefault("fill_corrections_seen", [])
        todo = live_hooks.new_corrections(self.store, seen)  # type: ignore[attr-defined]
        if not todo:
            return
        # keep this order: a failed order lookup still leaves the cid on order_record, so the
        # retry loop in retry_fill_proofs re-proves it (options_engineer review)
        for corr in todo:
            replaced = {str(x) for x in corr.get("replaced") or ()}
            for st in list(self.structures):  # type: ignore[attr-defined]
                cids = {f["cid"] for f in st.leg_fills
                        if f.get("cid") and (f["cid"] == corr.get("client_order_id")
                                             or str(f.get("slice_id")) in replaced)}
                for cid in sorted(cids):
                    st.leg_fills = live_hooks.collapse_for_reproof(st.leg_fills, cid)
                    try:
                        order = await self.broker.get_order_by_client_id(cid)  # type: ignore[attr-defined]
                    except Exception:
                        order = None
                    self._j("options.fill_corrected", structure_id=st.id, client_order_id=cid,  # type: ignore[attr-defined]
                            activity_id=corr.get("activity_id"))
                    if order is not None:
                        await self._prove_leg_fills(st, order)
            seen.append(str(corr.get("activity_id")))
            del seen[:-500]
        self._save()  # type: ignore[attr-defined]

    async def _retry_live_fees(self) -> None:
        pending: dict = dict(self.meta.get("fee_pending") or {})  # type: ignore[attr-defined]
        if not pending:
            return
        by_id = {st.id: st for st in self.structures}  # type: ignore[attr-defined]
        for cid, info in pending.items():
            st = by_id.get(info.get("structure_id"))
            ids = list(info.get("order_ids") or ())
            if st is None or not ids:
                self.meta["fee_pending"].pop(cid, None)  # type: ignore[attr-defined]
                continue
            acts: dict[str, dict] = {}
            try:
                for oid in ids:
                    for a in await self._order_fill_activities(oid):
                        if a.get("order_id") in ids and a.get("id"):
                            acts[str(a["id"])] = a
            except Exception:
                continue
            await self._record_live_fees(st, cid, ids, list(acts.values()))
        self._save()  # type: ignore[attr-defined]

    # ------------------------------------------------------------ exits
    @staticmethod
    def is_v2(st: Structure) -> bool:
        f = family_of(st.strategy, st.family)
        return f is not None and f not in LEGACY_FAMILIES

    async def _exit_due_v2(self, st: Structure, now: datetime) -> ExitReason | None:
        s = self.settings  # type: ignore[attr-defined]
        today = self._today(now)  # type: ignore[attr-defined]
        days_left = self._trading_days(today, st.expiry_date)  # type: ignore[attr-defined]
        if days_left is None and st.expiry_date <= today:
            days_left = 0
        f = family_of(st.strategy, st.family)
        assert f is not None
        try:
            quotes = await self._quotes([lg.symbol for lg in st.legs])  # type: ignore[attr-defined]
        except BrokerError as e:
            if e.uncertain or e.kind in ("auth",):
                raise
            quotes = {}
        bad = any(mark_problem(quotes.get(lg.symbol), now, s) for lg in st.legs)
        value = None if bad else self._value(st, quotes, "mid")  # type: ignore[attr-defined]
        spot = None
        shorts = [lg for lg in st.legs if lg.side == "sell"]
        if shorts:
            spot, _ = await self._spot_now(st.underlying, now)  # type: ignore[attr-defined]
        short_deltas = tuple(abs(q.delta) for lg in shorts if (q := quotes.get(lg.symbol)) is not None
                             and q.delta is not None)
        breached = False
        exdiv = False
        if spot is not None:
            for lg in shorts:
                q = quotes.get(lg.symbol)
                itm = spot > lg.strike if lg.type == "call" else spot < lg.strike
                if q is None or q.mid is None or not itm:
                    continue
                extrinsic = q.mid - abs(spot - lg.strike)
                if extrinsic <= 0.10:
                    breached = True
            if self._ex_dividend is not None and any(lg.type == "call" for lg in shorts):  # type: ignore[attr-defined]
                try:
                    ex = await _maybe(self._ex_dividend(st.underlying))  # type: ignore[attr-defined]
                    nxt = self._next_session_date(today)  # type: ignore[attr-defined]
                    exdiv = ex is not None and nxt is not None and ex <= nxt and any(
                        lg.type == "call" and spot > lg.strike for lg in shorts)
                except Exception:
                    exdiv = False
        broken = False
        if st.dir is not None:
            try:
                el = await _maybe(self.gate.is_entry_eligible(st.underlying, max(now, self._now())))  # type: ignore[attr-defined]
                reasons = " ".join(str(r) for r in (getattr(el, "reasons", ()) or ())).lower()
                trusted = getattr(el, "generated_at", None) is not None and not any(
                    w in reasons for w in ("stale", "health", "unavailable", "missing", "invalid", "insufficient"))
                broken = trusted and breaks_thesis(st.dir, getattr(el, "direction", None))
            except Exception:
                broken = False
        event_passed, event_deadline = await self._event_state(st, f, now, today)
        mandate = True
        if self._desk is not None and self._desk.mandate_active is not None:
            try:
                mandate = bool(await _maybe(self._desk.mandate_active(st)))
            except Exception:
                mandate = True  # an unreadable mandate never drops a hedge
        coverage = True
        monetize = False
        if f is Family.PROTECTIVE_PUT:
            try:
                snap = await _maybe(self._snapshot())  # type: ignore[attr-defined]
                lot = (st.equity_link or {}).get("position_id")
                held = self._lot_shares(snap, st.underlying, lot) if lot else self._held_shares(snap, st.underlying)
                coverage = held >= 100 * st.qty  # the original lot, not any same-symbol holding
            except Exception:
                coverage = True
            if self._desk is not None and self._desk.monetize_allowed is not None:
                try:
                    monetize = bool(await _maybe(self._desk.monetize_allowed(st)))
                except Exception:
                    monetize = False  # never take a hedge gain on an unreadable mandate
        opened = st.opened_at
        held = 0
        if opened:
            try:
                held = self._trading_days(datetime.fromisoformat(opened).date(), today) or 0  # type: ignore[attr-defined]
            except ValueError:
                held = 0
        x = ExitState(
            family=f, net_open_ps=st.net_open_ps if st.net_open_ps is not None else (st.entry_debit or 0.0),
            value_ps=value, max_profit=None if st.max_profit is None else st.max_profit / max(st.qty, 1),
            max_loss=(st.max_loss or 0.0) / max(st.qty, 1), trading_days_to_expiry=days_left,
            calendar_dte=(st.expiry_date - today).days, sessions_held=held, short_deltas=short_deltas,
            event_passed=event_passed, event_deadline=event_deadline, monetize_allowed=monetize,
            thesis_broken=broken, mandate_active=mandate, coverage_ok=coverage,
            ex_div_risk=exdiv, short_extrinsic_breached=breached,
        )
        return exit_reason_v2(x, s)

    async def _event_state(self, st: Structure, f: Family, now: datetime, today: date) -> tuple[bool | None, bool]:
        """(event_passed, event_deadline) per playbook_rules.md.

        Event long-vol: passed once the first regular session after the release has
        begun (exit by 11:00 ET that session); a moved or vanished event is a deadline.
        Short-vol (credit verticals, condor): a newly confirmed event on or before the
        next session is a deadline, so the exit happens by the preceding regular close."""
        from zoneinfo import ZoneInfo

        ev_raw = (st.entry_greeks or {}).get("event_at")
        ev: datetime | None = None
        if ev_raw:
            try:
                ev = datetime.fromisoformat(ev_raw)
            except ValueError:
                ev = None
        known, nxt = False, None
        if self._desk is not None and self._desk.earnings is not None:
            try:
                known, nxt = await _maybe(self._desk.earnings(st.underlying))
            except Exception:
                known, nxt = False, None
        nxt_session = self._next_session_date(today)  # type: ignore[attr-defined]
        passed: bool | None = None
        deadline = False
        if ev is not None:
            et = ZoneInfo("America/New_York")
            local = ev.astimezone(et) if ev.tzinfo else ev
            d = local.date()
            # pre-open releases trade that session; anything later trades the next one
            is_session = self._next_session_date(d - timedelta(days=1)) == d  # type: ignore[attr-defined]
            premarket = (local.hour, local.minute) < (9, 30) and is_session
            first = d if premarket else self._next_session_date(d)  # type: ignore[attr-defined]
            passed = first is not None and today >= first
            if known and nxt is not None and nxt != d and not passed:
                deadline = True  # rescheduled: next permitted close
            elif not known and not passed and today >= d:
                deadline = True  # event vanished from the calendar around its date
        if f in (Family.PUT_CREDIT_SPREAD, Family.CALL_CREDIT_SPREAD, Family.IRON_CONDOR):
            if known and nxt is not None and (nxt <= today or (nxt_session is not None and nxt <= nxt_session)):
                deadline = True
            if (st.earnings_cutoff_at or st.earnings_date) and await self._r10_deadline(st, now, known, nxt):
                deadline = True
        return passed, deadline

    async def _close_v2(self, st: Structure, reason: ExitReason, now: datetime) -> str:
        """Signed close: value_ps is + when we receive. Rungs walk from mid to natural;
        expiry/assignment-driven exits fall back to market without a usable quote."""
        from stock_agent.options_manager import _cid

        urgent = reason in (*_DEADLINE_EXITS, ExitReason.REPAIR) and st.close_attempts >= 1
        fracs: list[float | None] = [None] if urgent or st.close_attempts >= 3 else (
            [self.settings.limit_slippage_frac, 0.6, 1.0] if st.close_attempts == 0 else [1.0])  # type: ignore[attr-defined]
        status = "not sent"
        # an urgent close of a structure that can cost money to close (credit vertical,
        # condor) is a marketable limit capped at the package's maximum value, never market
        cap = close_value_floor(st.legs) if fracs == [None] else None
        rungs: list[Any] = list(fracs)  # a frac, None (market/cap) or ("px", value): a bounded live rung
        bounded: str | None = None
        i = -1
        while (i := i + 1) < len(rungs):
            frac = rungs[i]
            if i:
                ok, _ = await self._gate("exit")  # type: ignore[attr-defined]
                if not ok:
                    break
            limit: float | None = None
            quotes: dict[str, Any] = {}
            try:  # also read for a market close: the ledger scores the exit against these quotes
                quotes = await self._quotes([lg.symbol for lg in st.legs])  # type: ignore[attr-defined]
            except BrokerError as e:
                if e.uncertain or e.kind == "auth":
                    raise
                quotes = {}
            if isinstance(frac, tuple):
                limit = frac[1]
            elif frac is not None:
                mid = self._value(st, quotes, "mid")  # type: ignore[attr-defined]
                natural = self._value(st, quotes, "natural")  # type: ignore[attr-defined]
                if mid is not None and natural is not None:
                    import math
                    limit = math.floor((mid - max(mid - natural, 0.0) * frac) * 100 + 1e-6) / 100
                    if abs(limit) < 0.005:
                        limit = None  # never send a "-0.00" / zero-price limit
                if limit is None:
                    if reason in _DEADLINE_EXITS:
                        st.note("no usable quote for a deadline exit; closing at market")
                    else:
                        st.note("close skipped: no usable quote")
                        self._save()  # type: ignore[attr-defined]
                        return "no usable quote"
            elif cap is not None:
                import math
                limit = math.ceil(cap * 100 - 1e-6) / 100  # a whole cent, never a larger debit than the cap
            if limit is None and self._live_money():  # type: ignore[attr-defined]
                prices, bounded = await self._bounded_exit_prices(st, now)  # type: ignore[attr-defined]
                limit, rungs[i + 1:i + 1] = prices[0], [("px", p) for p in prices[1:]]
                await self._bounded_exit_used(st, reason, bounded)  # type: ignore[attr-defined]
            st.close_client_id = _cid("close", st.id, st.close_attempts * 10 + i)
            st.order_quotes[st.close_client_id] = self._leg_quotes(quotes, st.legs)
            exit_grade = weakest(  # the exit's own grades, never the entry's
                quotes[lg.symbol].grade if lg.symbol in quotes else QuoteGrade.UNAVAILABLE for lg in st.legs
            )
            # The ledger stores a conservative grade when quotes are missing; incomplete evidence remains unscorable.
            st.order_grades[st.close_client_id] = (QuoteGrade.INDICATIVE if exit_grade is QuoteGrade.UNAVAILABLE
                                                   else exit_grade).value
            st.exit_reason = reason.value
            st.state = StructState.CLOSING.value
            self._save()  # type: ignore[attr-defined]
            self._j("options.exit_submitted", structure_id=st.id, underlying=st.underlying,  # type: ignore[attr-defined]
                    reason=reason.value, attempt=st.close_attempts, rung=i, limit_value=limit)
            try:
                order = await self.broker.submit_raw_order(self._close_body_v2(st, limit))  # type: ignore[attr-defined]
            except BrokerError as e:
                if e.uncertain:
                    self._save()  # type: ignore[attr-defined]
                    raise
                st.state = StructState.OPEN.value
                st.close_attempts += 1
                st.note(f"close rejected: {e.message}")
                self._save()  # type: ignore[attr-defined]
                await self._rejected(st, "close", st.qty, e.message, f"Options close rejected: {st.underlying}",  # type: ignore[attr-defined]
                                     key=f"opt-close-{st.id}")
                if fracs == [None] and reason in _DEADLINE_EXITS:
                    await self._close_deadline_breach(st, reason, now, cap, "rejected")
                return f"rejected: {e.message}"
            st.close_order_id = order.id
            self._save()  # type: ignore[attr-defined]
            order = await self._wait_or_cancel(order)  # type: ignore[attr-defined]
            self._apply_close_order(st, order, now, fallback_state=StructState.OPEN,  # type: ignore[attr-defined]
                                    count_attempt=False)
            await self._prove_leg_fills(st, order)
            self._save()  # type: ignore[attr-defined]
            await self._flush_closed(now)  # type: ignore[attr-defined]
            status = order.status
            if st.st is StructState.CLOSED:
                st.close_breach = None
                self._save()  # type: ignore[attr-defined]
                return status
        st.close_attempts += 1
        self._save()  # type: ignore[attr-defined]
        if fracs == [None] and reason in _DEADLINE_EXITS:
            await self._close_deadline_breach(st, reason, now, cap, status, how=bounded)
        elif bounded is not None:
            await self._bounded_exit_unfilled(st, reason, bounded, status)  # type: ignore[attr-defined]
        return status

    async def _close_deadline_breach(self, st: Structure, reason: ExitReason, now: datetime,
                                     cap: float | None, status: str, *, how: str | None = None) -> None:
        """An urgent deadline close went unfilled: persist it, journal it and page the
        owner now. The next monitor pass resubmits (at the same cap); nothing is
        carried through the event silently."""
        price = f"capped at a {-cap:.2f} debit" if cap is not None else (f"bounded ({how})" if how else "at market")
        first = st.close_breach is None
        st.close_breach = f"{now.isoformat()} {reason.value}: urgent close {price} not filled ({status})"
        st.note(st.close_breach)
        self._save()  # type: ignore[attr-defined]
        self._j("options.exit_deadline_breach", structure_id=st.id, underlying=st.underlying,  # type: ignore[attr-defined]
                reason=reason.value, cap_debit=None if cap is None else -cap, status=status,
                attempt=st.close_attempts, first=first)
        await self._alert("critical", f"Options deadline exit not filled: {st.underlying}",  # type: ignore[attr-defined]
                          f"{st.id} {reason.value}: urgent close {price} not filled ({status}); "
                          "resubmitting every monitor pass", key=f"opt-close-breach-{st.id}")

    def exit_deadline_breaches(self) -> dict[str, str]:
        """Live structures whose urgent deadline close has gone unfilled (health/report)."""
        return {st.id: st.close_breach for st in self.structures  # type: ignore[attr-defined]
                if st.close_breach and st.st is not StructState.CLOSED}

    def _close_body_v2(self, st: Structure, value: float | None) -> dict:
        """Single leg: a positive price (we are long; wave 1 has no single shorts).
        mleg: positive limit = debit, negative = credit, so the close sends -value."""
        # The shared _close_body is limit-only (master 55f798d); only a paper V2 deadline
        # close may still go at market, so the market form is built here.
        body = self._close_body(st, 0.0 if value is None else value)  # type: ignore[attr-defined]
        if value is None:
            body.pop("limit_price", None)
            body["type"] = "market"
        elif len(st.legs) > 1:
            body.update(type="limit", limit_price=f"{-value:.2f}")
        return body

    # ------------------------------------------------------------ stress
    async def refresh_desk_stress(self, *, reason: str, now: datetime | None = None) -> DeskStressReadout | None:
        """Read-only: recompute combined stress for the reconciled book after a stock fill
        (or any caller). Takes no capital lock and never blocks equity admission. While the
        readout is breached or unavailable, stress-adding option opens are refused and only
        hedges may open (B re-proves the hedge reduces stress)."""
        if not self._desk_on():
            return None
        hooks = self._desk
        assert hooks is not None
        now = now or self._now()  # type: ignore[attr-defined]
        try:
            prepared, error = await self._prepare_desk_risk()
            if error is not None:
                raise ValueError(error)
            controls = await _maybe(self._risk_controls())  # type: ignore[attr-defined]
            if hooks.prepare is None:
                context = await _maybe(hooks.context(now))
            snap = await _maybe(self._snapshot())  # type: ignore[attr-defined]
            risk_now = self._now()  # type: ignore[attr-defined]
            if hooks.prepare is not None:
                context = hooks.context(risk_now, snapshot=snap, prepared=prepared, observe=False)
            full = RiskControls(
                pause_new_buys=getattr(controls, "pause_new_buys", False),
                drawdown=getattr(controls, "drawdown", RiskControls().drawdown),
                option_commitments=self.commitments(), options_desk=context,  # type: ignore[attr-defined]
            )
            reasons = tuple(self.risk.desk_stress_status(snap, controls=full, now=risk_now))  # type: ignore[attr-defined]
        except Exception as e:
            reasons = (f"desk_stress_unavailable:{type(e).__name__}",)
        self.last_desk_stress = DeskStressReadout(now, reason, reasons)
        self._j("options.desk_stress", reason=reason, reasons=list(reasons))  # type: ignore[attr-defined]
        return self.last_desk_stress
