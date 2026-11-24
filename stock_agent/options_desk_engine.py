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

import inspect
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from stock_agent.broker import BrokerError
from stock_agent.options_book import Leg, StructState, Structure, new_structure_id
from stock_agent.options_exits import ExitState, exit_reason_v2
from stock_agent.options_families import LEGACY_FAMILIES, Family, Role, Stage, View, family_of
from stock_agent.options_ideas import DeskIdea, IdeaSource, ProofKind, validate_idea
from stock_agent.options_payoff import payoff
from stock_agent.options_policy import MULTIPLIER, ExitReason, breaks_thesis, mark_problem
from stock_agent.options_registry import REGISTRY, FamilySpec, openable
from stock_agent.options_select import (
    ChainView, Selection, SelectionRequest, SelectReject, VolInputs, select, selection_max_loss_cap,
)
from stock_agent.options_structs import QuoteGrade
from stock_agent.options_tables import FEE_PER_CONTRACT, HARD_CAP_BPS, PROBATION_BPS, PROMOTED_BPS
from stock_agent.risk_manager import RiskControls, TradeIntent, TradeKind

if TYPE_CHECKING:  # pragma: no cover
    from stock_agent.options_manager import ScanOutcome

logger = logging.getLogger(__name__)

_OVERLAY_ROLES = frozenset({Role.HEDGE, Role.OVERLAY})
_DIRECTION_OF_VIEW = {View.BULLISH: "bullish", View.BEARISH: "bearish"}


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


# exits that must happen even without a usable quote (market fallback, urgent on retry)
_DEADLINE_EXITS = (ExitReason.TIME_EXIT, ExitReason.EX_DIVIDEND, ExitReason.SHORT_EXTRINSIC, ExitReason.DTE_EXIT,
                   ExitReason.EVENT_EXIT)


async def _maybe(x: Any) -> Any:
    return await x if inspect.isawaitable(x) else x


def _d(x: float) -> Decimal:
    return Decimal(str(round(x, 2)))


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
                          now: datetime) -> ChainView | None:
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
        grade = self._desk.option_feed_grade if self._desk else QuoteGrade.INDICATIVE.value
        quotes = {k: replace(q, grade=grade, source="alpaca", greeks_source="alpaca" if q.delta is not None else None)
                  for k, q in quotes.items()}
        vol: VolInputs | None = None
        if self._desk and self._desk.vol is not None:
            try:
                quotes, vol = await _maybe(self._desk.vol(sym, quotes, now))
            except Exception as e:  # ORATS unavailable: credit families reject on needs_greeks
                # a programming error (TypeError etc.) must be visible, not just a needs_greeks reject;
                # only the exception type is recorded, never provider text
                logger.warning("desk vol overlay unavailable for %s: %s", sym, type(e).__name__)
                self._j("options.desk_vol_unavailable", underlying=sym,  # type: ignore[attr-defined]
                        error_class=type(e).__name__)
        return ChainView(sym, spot, spot_at, today, dict(quotes), vol)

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
        spot, why = await self._spot_now(sym, now)  # type: ignore[attr-defined]
        if spot is None:
            return SelectReject(f, sym, "no_spot", why)
        chain = await self._desk_chain(sym, REGISTRY[f], spot, self._spot_at[sym], now)  # type: ignore[attr-defined]
        if chain is None:
            return SelectReject(f, sym, "no_expiry", "no listed contracts")
        snap = await _maybe(self._snapshot()) if idea is not None else None  # type: ignore[attr-defined]
        kw = await self._selection_inputs(idea, f, sym, snap)
        if idea is not None:
            kw["conviction"] = idea.proof.effective_conviction
        return select(self._request(f, v, chain, now, **kw))

    async def _selection_inputs(self, idea: DeskIdea | None, f: Family, sym: str, snap: Any) -> dict[str, Any]:
        """The idea-dependent selection inputs, shared by preview and the open path."""
        kw: dict[str, Any] = {}
        hooks = self._desk
        if hooks is not None and hooks.condor_universe is not None:
            try:
                kw["condor_universe"] = frozenset(await _maybe(hooks.condor_universe()))
            except Exception:
                kw["condor_universe"] = None
        if idea is None:
            return kw
        proof = idea.proof
        if f in (Family.LONG_STRADDLE, Family.LONG_STRANGLE):
            kw["track"] = "event" if proof.kind == ProofKind.EVENT_VOL else "cheap"
            if proof.event_at is not None:
                kw["event_date"] = self._today(proof.event_at)  # type: ignore[attr-defined]
            kw["event_move"] = self._fresh_event_move(idea, self._now())  # type: ignore[attr-defined]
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

    def _request(self, f: Family, v: View, chain: ChainView, now: datetime, **kw: Any) -> SelectionRequest:
        return SelectionRequest(f, v, chain, now, self.settings,  # type: ignore[attr-defined]
                                self._calendar_days, **kw)  # type: ignore[attr-defined]

    # ------------------------------------------------------------ evaluate
    async def evaluate_idea(self, idea: DeskIdea, *, deadline: datetime) -> ScanOutcome:
        from stock_agent.options_manager import ScanOutcome

        sym = idea.underlying.upper()
        if not self._desk_on():
            return ScanOutcome(sym, None, "options desk disabled", final=False)
        now = self._now()  # type: ignore[attr-defined]
        if now >= deadline:
            return ScanOutcome(sym, None, "idea deadline passed", final=False)
        why = validate_idea(idea, now)
        if why:
            return ScanOutcome(sym, None, f"idea: {why}")
        allowed = openable(self.settings, stage_of=self._stage)  # type: ignore[attr-defined]
        wanted = [f for f in dict.fromkeys(((idea.family_hint,) if idea.family_hint else ()) + idea.proof.families)
                  if f in allowed]
        if not wanted:
            return ScanOutcome(sym, None, "no openable family for this idea")
        async with self._lock:  # type: ignore[attr-defined]
            self._ensure_loaded()  # type: ignore[attr-defined]
            blocker = self.open_blocker()  # type: ignore[attr-defined]
            if blocker:
                return ScanOutcome(sym, None, blocker, final=False)
            ok, gate_why = await self._gate("entry")  # type: ignore[attr-defined]
            if not ok:
                return ScanOutcome(sym, None, f"market gate: {gate_why}", final=False)
            last: ScanOutcome | None = None
            for f in wanted:
                if self._now() >= deadline:  # type: ignore[attr-defined]
                    return ScanOutcome(sym, None, "idea deadline passed", final=False)
                # legacy families too: one admission path (quote grade, R3/stress, source cap)
                last = await self._desk_open(idea, f, deadline)
                if last.opened:
                    return last
            assert last is not None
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
        level = account.options_trading_level
        if level is None or level < spec.min_options_level:
            return ScanOutcome(sym, None, f"options level {level} below {spec.min_options_level}", final=False)
        equity = float(account.equity)
        stage = self._stage(f)
        probation = stage is not Stage.ACTIVE
        bps = PROBATION_BPS if probation else min(PROMOTED_BPS.get(f, PROBATION_BPS), HARD_CAP_BPS)
        snap = await _maybe(self._snapshot())  # type: ignore[attr-defined]
        chain = await self._desk_chain(sym, spec, spot, self._spot_at[sym], now)  # type: ignore[attr-defined]
        if chain is None:
            return ScanOutcome(sym, None, "no listed contracts in the window")
        kw = await self._selection_inputs(idea, f, sym, snap)
        shares = int(kw.get("protected_shares", 0))
        ratios = (1,) * spec.legs
        cap = selection_max_loss_cap(equity * bps / 10_000, ratios)
        sel = select(self._request(
            f, idea.proof.view, chain, now, conviction=idea.proof.effective_conviction, max_loss_cap=cap, **kw))
        if isinstance(sel, SelectReject):
            return ScanOutcome(sym, None, f"select: {sel.reason}")
        if self._now() >= deadline:  # type: ignore[attr-defined]
            return ScanOutcome(sym, None, "idea deadline passed", final=False)
        lots = self._lots(spec, sel, stage, equity, idea)
        if probe == "pending":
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
        if hooks.earnings is not None:
            try:
                earnings_known, nxt = await _maybe(hooks.earnings(sym))
                spanning = bool(earnings_known and nxt is not None and nxt <= sel.expiry)
            except Exception:
                earnings_known, spanning = False, False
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

        def intent_for(rung: float, reservation: Any = None) -> TradeIntent:
            return TradeIntent(
                kind=TradeKind.OPTION_OPEN, symbol=sym, qty=Decimal(lots), fee=_d(FEE_PER_CONTRACT * contracts),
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
                structure_id=sid, signal_at=idea.proof.asof, quote_at=self._spot_at[sym],  # type: ignore[attr-defined]
                analysis_price=Decimal(str(spot)),
            )

        intent = intent_for(sel.ladder_ps[0])
        # S12 reconcile-before-trade: a fresh broker read inside this same locked evaluation
        # (manager lock held, nothing reserved or sent yet); any unknown position vetoes.
        veto = await self._reconcile_before_open_locked(sym, now=self._now())  # type: ignore[attr-defined]
        if veto:
            return ScanOutcome(sym, None, veto, final=False)
        prepared, err = await self._prepare_desk_risk()
        if err:
            return ScanOutcome(sym, None, err, final=False)
        async with self._capital_lock_cm():  # type: ignore[attr-defined]
            if generation is not None and getattr(lock, "generation", None) != generation:
                return ScanOutcome(sym, None, "capital changed while pricing", final=False)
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
            if idea.proof.kind is ProofKind.EVENT_VOL and self._fresh_event_move(idea, now_at_reserve) is None:
                return ScanOutcome(sym, None, "event_move_unavailable", final=False)
            st = self._v2_structure(sid, idea, spec, sel, lots, stage, risk, now, shares=shares)
            for note in risk.notes:
                st.note(note)
            st.open_client_id = _cid("open", st.id)
            self.structures.append(st)  # type: ignore[attr-defined]
            self._save()  # type: ignore[attr-defined]
        st.order_quotes[st.open_client_id] = self._leg_quotes(chain.quotes, sel.legs)
        st.order_grades[st.open_client_id] = sel.grade.value
        self._save()  # type: ignore[attr-defined]
        return await self._v2_submit(st, sel, intent_for, risk, idea=idea)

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
                         risk: Any, *, idea: DeskIdea) -> ScanOutcome:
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
            if idea.proof.kind is ProofKind.EVENT_VOL and self._fresh_event_move(idea, self._now()) is None:  # type: ignore[attr-defined]
                st.state = StructState.VOID.value
                st.note("event_move_unavailable")
                self._save()  # type: ignore[attr-defined]
                return ScanOutcome(st.underlying, None, "event_move_unavailable", final=False)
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
            await self._credit_probe_on_fill(st, order)
            if st.st is not StructState.VOID:
                break
        if st.st is StructState.OPEN:
            self._j("options.opened", structure_id=st.id, underlying=st.underlying,  # type: ignore[attr-defined]
                    family=st.family, qty=st.qty, net_open_ps=st.net_open_ps, max_loss=st.max_loss)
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
        rec = self.meta.get(self.CREDIT_PROBE_KEY) or {}  # type: ignore[attr-defined]
        return str(rec.get("state") or "pending")

    def clear_credit_probe_latch(self, *, by: str) -> None:
        """Owner action after inspecting the broker: re-arms the one-lot probe."""
        prev = self.meta.pop(self.CREDIT_PROBE_KEY, None)  # type: ignore[attr-defined]
        self._save()  # type: ignore[attr-defined]
        self._j("options.credit_probe_cleared", by=by, previous=prev)  # type: ignore[attr-defined]

    async def _credit_probe_latch(self, st: Structure, why: str) -> None:
        self.meta[self.CREDIT_PROBE_KEY] = {  # type: ignore[attr-defined]
            "state": "latched", "reason": why, "structure_id": st.id, "family": st.family,
            "at": self._now().isoformat()}  # type: ignore[attr-defined]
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
        self.meta[self.CREDIT_PROBE_KEY] = {"state": "verified", "structure_id": st.id, "net": r.net,  # type: ignore[attr-defined]
                                            "at": self._now().isoformat()}  # type: ignore[attr-defined]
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
        """Per-leg fill evidence from the broker order: one cumulative record per order and contract."""
        cid = order.client_order_id or (st.open_client_id if purpose == "open" else st.close_client_id) or ""
        idx = {(f.get("cid"), f.get("contract")): i for i, f in enumerate(st.leg_fills)}
        children = list(order.legs or ())
        if not children and len(st.legs) == 1:
            children = [order]
        for bo in children:
            sym = bo.symbol or (st.legs[0].symbol if len(st.legs) == 1 else "")
            qty = int(round(bo.filled_qty or 0))
            if not sym or qty <= 0 or bo.filled_avg_price is None:
                continue
            at = bo.filled_at or order.filled_at or order.updated_at or self._now()  # type: ignore[attr-defined]
            rec = {"cid": cid, "purpose": purpose, "contract": sym, "qty": qty if bo.side == "buy" else -qty,
                   "price": float(bo.filled_avg_price), "at": at.isoformat()}
            # broker leg fills are cumulative per order: keep the latest reading, the ledger
            # records the increment as its own slice
            i = idx.get((cid, sym))
            if i is None:
                idx[(cid, sym)] = len(st.leg_fills)
                st.leg_fills.append(rec)
            elif abs(rec["qty"]) > abs(int(st.leg_fills[i]["qty"])):
                st.leg_fills[i] = rec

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
        return passed, deadline

    async def _close_v2(self, st: Structure, reason: ExitReason, now: datetime) -> str:
        """Signed close: value_ps is + when we receive. Rungs walk from mid to natural;
        expiry/assignment-driven exits fall back to market without a usable quote."""
        from stock_agent.options_manager import _cid

        urgent = reason in (*_DEADLINE_EXITS, ExitReason.REPAIR) and st.close_attempts >= 1
        fracs: list[float | None] = [None] if urgent or st.close_attempts >= 3 else (
            [self.settings.limit_slippage_frac, 0.6, 1.0] if st.close_attempts == 0 else [1.0])  # type: ignore[attr-defined]
        status = "not sent"
        for i, frac in enumerate(fracs):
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
            if frac is not None:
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
            st.close_client_id = _cid("close", st.id, st.close_attempts * 10 + i)
            st.order_quotes[st.close_client_id] = self._leg_quotes(quotes, st.legs)
            st.order_grades[st.close_client_id] = (  # the exit's own feed grade, never the entry's
                self._desk.option_feed_grade if self._desk else QuoteGrade.INDICATIVE.value)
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
                return f"rejected: {e.message}"
            st.close_order_id = order.id
            self._save()  # type: ignore[attr-defined]
            order = await self._wait_or_cancel(order)  # type: ignore[attr-defined]
            self._apply_close_order(st, order, now, fallback_state=StructState.OPEN,  # type: ignore[attr-defined]
                                    count_attempt=False)
            self._save()  # type: ignore[attr-defined]
            await self._flush_closed(now)  # type: ignore[attr-defined]
            status = order.status
            if st.st is StructState.CLOSED:
                return status
        st.close_attempts += 1
        self._save()  # type: ignore[attr-defined]
        return status

    def _close_body_v2(self, st: Structure, value: float | None) -> dict:
        """Single leg: a positive price (we are long; wave 1 has no single shorts).
        mleg: positive limit = debit, negative = credit, so the close sends -value."""
        if len(st.legs) == 1:
            return self._close_body(st, value)  # type: ignore[attr-defined]
        body = self._close_body(st, None)  # type: ignore[attr-defined]
        if value is not None:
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
