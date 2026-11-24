"""Production R3 inputs. Network reads precede the shared account capital lock."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, NamedTuple

from stock_agent.ibkr_options_risk import TierAnchor, advance_tier, enabled, tier_policy
from stock_agent.margin_capacity import MarginCapacity
from stock_agent.market_calendar import ET
from stock_agent.options_book import StructState
from stock_agent.options_desk_risk import (
    BrakeState,
    DeskRiskContext,
    PackageRisk,
    greeks_from_stress_legs,
    observe_brake,
    risk_profile_from_config,
    stress_legs_from,
)
from stock_agent.options_families import Stage, family_of
from stock_agent.options_ledger import LedgerError
from stock_agent.options_registry import REGISTRY, openable
from stock_agent.options_select import ChainView
from stock_agent.options_structs import LegSpec
from stock_agent.risk_manager import classify_symbol

ZERO = Decimal(0)


class DeskContextUnavailable(ValueError):
    """A missing or unverified input must not become an empty book."""


def _money(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise DeskContextUnavailable("invalid desk money")
    return result


@dataclass(frozen=True)
class _Position:
    sid: str
    underlying: str
    state: StructState
    quantity: int
    legs: tuple[LegSpec, ...]
    max_loss: Decimal
    strategy: str
    family: str | None
    earnings_date: str | None
    earnings_cutoff_at: str | None
    earnings_session_distance: int | None
    certified_max_loss: float | None


@dataclass(frozen=True)
class PreparedDeskRisk:
    positions: tuple[_Position, ...]
    packages: tuple[PackageRisk, ...]
    recovery: tuple[date, ...] = ()


class _LegSelection(NamedTuple):
    legs: tuple[LegSpec, ...]


class DeskContextService:
    """The manager owns structure lifecycle; the ledger owns durable R3 accounting."""

    def __init__(
        self, *, config: Any, options: Callable[[], Any], ledger: Any, calendar: Any,
        spot: Callable[[str], Awaitable[Any]],
        sector: Callable[[str], str | None] | None = None,
        earnings: Callable[[str], tuple[bool, date | None]] | None = None,
        dividends: Callable[[str], Any] | None = None,
        quote_grade: str = "indicative", quote_delay_s: int = 0,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.config, self.options, self.ledger, self.calendar = config, options, ledger, calendar
        self.spot, self.sector, self.earnings, self.dividends = spot, sector, earnings, dividends
        self.quote_grade, self.quote_delay_s = quote_grade, quote_delay_s
        self.clock = clock

    def _positions(self) -> tuple[_Position, ...]:
        manager = self.options()
        rows = manager.commitments()  # also requires a successfully loaded book
        losses = {row.structure_id: row.max_loss for row in rows}
        positions = tuple(
            _Position(
                row.id, row.underlying, row.st, row.qty,
                tuple(LegSpec(leg.symbol, leg.side, leg.type, leg.strike, date.fromisoformat(leg.expiry),
                              leg.ratio) for leg in row.legs),
                losses[row.id], row.strategy, row.family, row.earnings_date,
                row.earnings_cutoff_at, row.earnings_session_distance, row.certified_max_loss,
            )
            for row in manager.live()
        )
        if (len(rows) != len(positions) or len(losses) != len(rows)
                or any(p.quantity <= 0 or not p.legs or p.max_loss <= ZERO
                       or p.state in (StructState.UNKNOWN, StructState.REPAIR) for p in positions)):
            raise DeskContextUnavailable("option structures not reconciled")
        return positions

    async def prepare(self, now: datetime, *, exclude: str | None = None) -> PreparedDeskRisk:
        """Fetch real marks outside capital lock; never substitute stale entry Greeks."""
        positions = self._positions()
        priced = tuple(row for row in positions if row.sid != exclude)
        day = now.astimezone(ET).date()
        completed = self.calendar.previous_session(day)
        if not priced:
            return PreparedDeskRisk(positions, (), await self._prepare_recovery(completed))
        names = tuple(dict.fromkeys(row.underlying for row in priced))
        contracts = sorted({leg.symbol for row in priced for leg in row.legs})
        recovery, quotes, *spots = await asyncio.gather(
            self._prepare_recovery(completed), self.options()._quotes(contracts),
            *(self.spot(symbol) for symbol in names),
        )
        spot_by_symbol = dict(zip(names, spots, strict=True))
        quotes = {symbol: (quote if getattr(quote, "quote_clock_source", None) == "ibkr_gateway"
                           else replace(quote, grade=self.quote_grade)) for symbol, quote in quotes.items()}
        packages = []
        for row in priced:
            sym = row.underlying
            spot = spot_by_symbol[sym]
            if spot is None or getattr(spot, "symbol", sym) != sym:
                raise DeskContextUnavailable("held option underlying quote unavailable")
            px, at = spot if isinstance(spot, tuple) else (
                spot.price, getattr(spot, "at", None) or getattr(spot, "as_of", None),
            )
            classified = classify_symbol(sym, self.sector(sym) if self.sector is not None else None)
            sector = "Broad Index ETF" if sym in {"SPY", "QQQ", "IWM"} else classified.sector.value
            exps = tuple(sorted({leg.expiry for leg in row.legs}))
            risk_legs = stress_legs_from(
                _LegSelection(row.legs), ChainView(sym, px, at, day, quotes),
                lots=row.quantity, issuer=classified.issuer,
                dividends=self.dividends(sym) if self.dividends is not None else None,
                quote_delay_s=self.quote_delay_s,
            )
            f = family_of(row.strategy, row.family)
            credit = f in REGISTRY and REGISTRY[f].credit
            verified_xsp = (enabled(self.config) and sym == "XSP"
                            and all(leg.xsp_settlement_verified for leg in risk_legs))
            assignment = sum(
                (abs(leg.shares) * (leg.strike if leg.right == "put" else leg.spot * Decimal("1.20"))
                 for leg in risk_legs if credit and not verified_xsp and leg.contracts < 0), ZERO,
            )
            known, event = (True, None) if verified_xsp or sym in {"SPY", "QQQ", "IWM"} else (
                self.earnings(sym) if self.earnings is not None else (False, None)
            )
            # An unknown event schedule cannot free up the earnings budget.
            spanning = not known or event is not None and day <= event <= max(exps)
            earnings_eligible, earnings_loss = not credit, None
            if (f in {"put_credit_spread", "call_credit_spread"}
                    and (row.earnings_date is not None or row.earnings_cutoff_at is not None)):
                # Durable entry/revision contract; never clear expiry overlap merely
                # because a later feed moved the date or the release has passed.
                spanning = True
                certified = _money(row.certified_max_loss) if row.certified_max_loss is not None else ZERO
                if certified > ZERO:
                    earnings_loss = max(certified, row.max_loss)
                try:
                    booked_event = date.fromisoformat(row.earnings_date)
                    cutoff = datetime.fromisoformat(row.earnings_cutoff_at)
                except (TypeError, ValueError):
                    pass  # malformed or incomplete handoff stays ineligible
                else:
                    prior = self.calendar.previous_session(booked_event)
                    earnings_eligible = (
                        sym not in {"SPY", "QQQ", "IWM"} and row.quantity == 1 and certified > ZERO
                        and type(row.earnings_session_distance) is int and row.earnings_session_distance > 7
                        and day <= booked_event <= max(exps)
                        and (event is None or booked_event <= event)
                        and cutoff.utcoffset() is not None and day < cutoff.astimezone(ET).date()
                        and prior is not None and cutoff == prior.closes_at
                    )
            packages.append(PackageRisk(
                row.sid, classified.issuer, sector, exps, row.max_loss, greeks_from_stress_legs(risk_legs, day),
                assignment, spanning, earnings_eligible, risk_legs, earnings_loss, net_credit=credit,
                directional_groups=classified.clusters,
                certified_loss=(_money(row.certified_max_loss)
                                if enabled(self.config) and row.certified_max_loss is not None else None),
            ))
        return PreparedDeskRisk(positions, tuple(packages), recovery)

    @staticmethod
    def _unrealized(snapshot: Any, positions: tuple[_Position, ...]) -> Decimal:
        expected: Counter = Counter()
        pending: Counter = Counter()
        for row in positions:
            book = pending if row.state is StructState.PENDING else expected
            for leg in row.legs:
                sign = 1 if leg.side == "buy" else -1
                book[leg.symbol, sign] += row.quantity * leg.ratio
        actual: Counter = Counter()
        total = ZERO
        for leg in snapshot.legs:
            qty = _money(leg.qty)
            if (not qty or qty != qty.to_integral_value() or leg.multiplier != 100
                    or not leg.price_ok or leg.price is None or _money(leg.price) < ZERO
                    or _money(leg.avg_cost) <= ZERO):
                raise DeskContextUnavailable("broker option mark unverified")
            actual[leg.occ_symbol, 1 if qty > 0 else -1] += int(abs(qty))
            total += (_money(leg.price) - _money(leg.avg_cost)) * qty * leg.multiplier
        if any(not expected[k] <= actual[k] <= expected[k] + pending[k]
               for k in expected.keys() | actual.keys()):
            raise DeskContextUnavailable("broker option inventory mismatch")
        return total

    def _session(self, now: datetime, snapshot: Any, *, closing: bool):
        day = now.astimezone(ET).date()
        day_session = self.calendar.session_on(day)
        next_session = self.calendar.next_session(day)
        if (day_session is None or next_session is None
                or snapshot.as_of.astimezone(ET).date() != day
                or abs(now - snapshot.as_of) > timedelta(seconds=60)
                or (closing and snapshot.as_of < day_session.closes_at)):
            raise DeskContextUnavailable("desk session or snapshot unverified")
        return day, next_session.date

    def _tier_anchor(self) -> TierAnchor | None:
        if not enabled(self.config):
            return None
        from stock_agent.session_records import get

        raw = get(self.ledger.store, "equity_tier")
        if raw is None:
            return None
        return TierAnchor.from_record({k: v for k, v in raw.items() if k not in {"saved_at", "previous"}})

    def current_ibkr_policy(self, now: datetime):
        """Selector's read-only tier view; final risk still binds the same stored anchor."""
        anchor = self._tier_anchor()
        return (tier_policy(self.config, anchor.tier) if anchor is not None and anchor.session == now.astimezone(ET).date()
                and anchor.source_at <= now else None)

    def observe_session_start(self, now: datetime, *, snapshot: Any) -> TierAnchor | None:
        """Record the first verified broker NLV in the first 15 minutes, never intraday."""
        if not enabled(self.config) or snapshot is None:
            return None
        from stock_agent.session_records import save_once

        day = now.astimezone(ET).date()
        session = self.calendar.session_on(day)
        if session is None or not session.opens_at <= now < session.opens_at + timedelta(minutes=15):
            return None
        cap = getattr(snapshot, "margin_capacity", None)
        if (not isinstance(cap, MarginCapacity) or not cap.ready or cap.currency != "USD"
                or cap.at.utcoffset() is None or not session.opens_at <= cap.at <= now
                or not session.opens_at <= snapshot.as_of <= now
                or max(now - cap.at, now - snapshot.as_of) > timedelta(seconds=60)
                or cap.equity != _money(snapshot.equity)):
            return None
        previous = self.calendar.previous_session(day)
        with self.ledger.store.transaction():
            prior = self._tier_anchor()
            if prior is not None and prior.session == day:
                return prior
            anchor = advance_tier(prior, session=day, previous=previous.date if previous is not None else None,
                                  source_at=cap.at, equity=cap.equity)
            save_once(self.ledger.store, "equity_tier", day.isoformat(), anchor.to_record())
            return anchor

    def _brake_policy(self, day: date, snapshot: Any):
        base = risk_profile_from_config(self.config)
        anchor = self._tier_anchor()
        equity = _money(snapshot.equity)
        if anchor is not None and anchor.session <= day:
            return tier_policy(self.config, anchor.tier).brake_profile(base), anchor.budget_equity(equity)
        return base, equity

    def _read_brake(self):
        raw, checkpoint = self.ledger.load_desk_brake()
        state = BrakeState.from_record(raw) if raw is not None else BrakeState()
        if checkpoint is None:
            if raw is not None:
                raise DeskContextUnavailable("desk P&L baseline unavailable")
            return state, None
        required = {"date", "index", "pnl", "closed"}
        if (raw is None or not isinstance(checkpoint, Mapping)
                or set(checkpoint) not in (required, required | {"loss_floor"})
                or type(checkpoint["closed"]) is not bool or not isinstance(checkpoint["pnl"], str)
                or type(checkpoint["index"]) is not int or checkpoint["index"] < 0):
            raise DeskContextUnavailable("desk P&L checkpoint invalid")
        last_index = checkpoint["index"]
        if checkpoint["closed"]:
            valid = bool(state.closes and state.closes[-1].session == last_index)
        else:
            valid = not state.closes and last_index == 0 and state.last_observed == 0
        if not valid:
            raise DeskContextUnavailable("desk P&L checkpoint invalid")
        floor = _money(checkpoint.get("loss_floor", 0))
        if not checkpoint["closed"] or state.last_observed > last_index:
            # Old checkpoints did not record the worst observation. Keep at least
            # the latest known loss when upgrading or recovering them.
            observed = state.last_rolling - sum((row.pnl for row in state.closes), ZERO)
            floor = min(floor, observed)
        return state, {**checkpoint, "loss_floor": str(floor)}

    async def _prepare_recovery(self, completed: Any) -> tuple[date, ...]:
        _, checkpoint = self._read_brake()
        if checkpoint is None or completed is None:
            return ()
        last = date.fromisoformat(checkpoint["date"])
        if completed.date < last or completed.date == last and checkpoint["closed"]:
            return ()
        rows = await self.calendar.session_history(last, completed.date)
        if not rows or rows[0].date != last or rows[-1].date != completed.date:
            raise DeskContextUnavailable("broker session history unavailable for desk close recovery")
        return tuple(row.date for row in rows)

    def _recover(self, now, *, completed, state, checkpoint, cumulative, equity, profile, history):
        if checkpoint is None or completed is None:
            return state, checkpoint, []
        last = date.fromisoformat(checkpoint["date"])
        start = checkpoint["index"]
        if completed.date < last or completed.date == last and checkpoint["closed"]:
            return state, checkpoint, []
        if not history:
            cached = self.calendar.sessions_between(last, completed.date)
            history = tuple(row.date for row in cached) if cached is not None else ()
        days = tuple(day for day in history if last <= day <= completed.date)
        if not days or days[0] != last or days[-1] != completed.date or days != tuple(sorted(set(days))):
            raise DeskContextUnavailable("broker session history unavailable for desk close recovery")
        index = start + int(checkpoint["closed"])
        missed = days[int(checkpoint["closed"]):]
        # A gain during an unverified gap must not erase known or newly recovered
        # losses. Re-anchor at the actual mark even if we used a conservative loss.
        gap = cumulative - _money(checkpoint["pnl"])
        loss = min(ZERO, gap, _money(checkpoint["loss_floor"]))
        events = []
        stamp = now.isoformat()
        for offset, day in enumerate(missed):
            session = index + offset
            pnl = loss if day == completed.date else ZERO
            decision = observe_brake(state, session=session, pnl=pnl, equity=equity, profile=profile, closing=True)
            if not decision.state.closes or decision.state.closes[-1].session != session:
                raise DeskContextUnavailable("desk missed close could not be booked")
            state = decision.state
            detail = {"session_index": session, "session_date": day.isoformat(), "desk_pnl": str(pnl)}
            events.extend((name, stamp, detail) for name in decision.events)
        detail = {
            "session_index": state.closes[-1].session, "session_date": completed.date.isoformat(),
            "desk_pnl": str(loss), "observed_gap_pnl": str(gap), "missed_sessions": len(missed),
            "statement": f"session close missed, gap booked on {completed.date.isoformat()}",
        }
        events.append(("desk_session_close_recovered", stamp, detail))
        checkpoint = {"date": detail["session_date"], "index": detail["session_index"], "pnl": str(cumulative),
                      "closed": True, "loss_floor": "0"}
        return state, checkpoint, events

    def _brake(self, now: datetime, day: date, snapshot: Any, cumulative: Decimal, *, closing: bool, observe: bool,
               history: tuple[date, ...] = ()):
        state, checkpoint = self._read_brake()
        profile, equity = self._brake_policy(day, snapshot)
        inception = checkpoint is None
        events = []
        if inception:
            # The account may already own options. Anchor at the first reconciled
            # broker mark; prior P&L isn't counted or reconstructed.
            baseline, index = _money(cumulative), 0
            checkpoint = {"date": day.isoformat(), "index": 0, "pnl": str(baseline), "closed": False, "loss_floor": "0"}
        else:
            previous = self.calendar.previous_session(day)
            state, checkpoint, events = self._recover(
                now, completed=previous, state=state, checkpoint=checkpoint, cumulative=cumulative,
                equity=equity, profile=profile, history=history,
            )
            last = date.fromisoformat(checkpoint["date"])
            past_index = checkpoint["index"]
            baseline = _money(checkpoint["pnl"])
            if not checkpoint["closed"]:
                if last != day:
                    raise DeskContextUnavailable("initial desk P&L checkpoint invalid")
                index = 0
            else:
                if last == day and closing:
                    return None, past_index  # immutable close, safe under retries/restarts
                if previous is None or previous.date != last:
                    raise DeskContextUnavailable("prior desk session close unavailable")
                index = past_index + 1
        pnl = cumulative - baseline
        decision = observe_brake(state, session=index, pnl=pnl, equity=equity, profile=profile, closing=closing)
        if decision.reasons and decision.state == state and not decision.events and closing:
            raise DeskContextUnavailable("desk session close not accepted")
        if observe:
            stamp = now.isoformat()
            detail = {"session_index": index, "session_date": day.isoformat(), "desk_pnl": str(pnl)}
            events.extend((name, stamp, detail) for name in decision.events)
            if inception:
                events.insert(0, ("desk_pnl_inception", stamp, {
                    **detail, "statement": "Desk P&L history starts at inception.",
                }))
            if closing:
                checkpoint = {"date": day.isoformat(), "index": index, "pnl": str(cumulative),
                              "closed": True, "loss_floor": "0"}
            else:
                checkpoint = {**checkpoint, "loss_floor": str(min(pnl, _money(checkpoint["loss_floor"])))}
            self.ledger.save_brake(decision.state.to_record(), events, checkpoint=checkpoint)
        return decision, index

    def context(
        self, now: datetime, *, snapshot: Any, prepared: PreparedDeskRisk, exclude: str | None = None,
        observe: bool = True,
    ) -> DeskRiskContext:
        """No network I/O. Opening calls hold the shared lock through reservation."""
        day, next_day = self._session(now, snapshot, closing=False)
        anchor = self._tier_anchor()
        positions = self._positions()
        if positions != prepared.positions or {p.sid for p in positions if p.sid != exclude} != {
            p.structure_id for p in prepared.packages
        }:
            raise DeskContextUnavailable("option inventory changed while pricing")
        if any(not leg.fresh(now) for package in prepared.packages for leg in package.stress_legs):
            raise DeskContextUnavailable("held option stress marks stale")
        unrealized = self._unrealized(snapshot, positions)
        realized, rows = self.ledger.desk_risk_totals(day, through=now)
        brake, index = self._brake(now, day, snapshot, realized + unrealized, closing=False, observe=observe,
                                  history=prepared.recovery)
        eligible = [(sid, loss) for sid, loss in rows if sid != exclude]
        manager = self.options()
        active = self.quote_grade == "realtime" and any(
            manager._stage(family) is Stage.ACTIVE for family in openable(manager.settings, stage_of=manager._stage)
        )
        return DeskRiskContext(
            day, next_day, prepared.packages, sum((loss for _, loss in eligible), ZERO), len(eligible),
            not active or brake.probation_only, brake,
            profile=risk_profile_from_config(self.config), session_index=index, tier_anchor=anchor,
        )

    def close_session(self, now: datetime, *, snapshot: Any, history: tuple[date, ...] = ()) -> bool:
        """Persist the verified exchange close; a missing close does not become zero P&L."""
        try:
            day, _ = self._session(now, snapshot, closing=True)
            unrealized = self._unrealized(snapshot, self._positions())
            realized, _ = self.ledger.desk_risk_totals(day, through=now)
            self._brake(now, day, snapshot, realized + unrealized, closing=True, observe=True, history=history)
        except (ArithmeticError, KeyError, LedgerError, TypeError, ValueError):
            return False
        return True

    async def close_session_guarded(self, now: datetime, *, snapshot: Any) -> bool:
        """Use the same lock order as openings; fetch old calendar rows first if needed."""
        history = await self._prepare_recovery(self.calendar.previous_session(now.astimezone(ET).date()))
        manager = self.options()
        async with manager._lock, manager._capital_lock_cm():
            current = self.clock()
            if now.astimezone(ET).date() != current.astimezone(ET).date():
                return False
            return self.close_session(current, snapshot=snapshot, history=history)

    def _completed_session(self, now: datetime):
        day = now.astimezone(ET).date()
        today = self.calendar.session_on(day)
        return today if today is not None and now >= today.closes_at else self.calendar.previous_session(day)

    async def recover_missed_close(self, now: datetime, *, snapshot: Any) -> bool:
        """Startup recovery also runs while the exchange is closed, without option-chain quotes."""
        completed = self._completed_session(now)
        history = await self._prepare_recovery(completed)
        if not history:
            return True
        manager = self.options()
        async with manager._lock, manager._capital_lock_cm():
            current = self.clock()
            if (snapshot is None or self._completed_session(current) != completed
                    or abs(current - snapshot.as_of) > timedelta(seconds=60)):
                return False
            try:
                state, checkpoint = self._read_brake()
                unrealized = self._unrealized(snapshot, self._positions())
                day = current.astimezone(ET).date()
                realized, _ = self.ledger.desk_risk_totals(day, through=current)
                profile, equity = self._brake_policy(completed.date, snapshot)
                state, checkpoint, events = self._recover(
                    current, completed=completed, state=state, checkpoint=checkpoint, cumulative=realized + unrealized,
                    equity=equity, profile=profile, history=history,
                )
                if events:
                    self.ledger.save_brake(state.to_record(), events, checkpoint=checkpoint)
            except (ArithmeticError, KeyError, LedgerError, TypeError, ValueError):
                return False
        return True

    def last_recovery_line(self) -> str | None:
        day = self.ledger.last_recovered_session()
        return f"session close missed, gap booked on {day.isoformat()}" if day is not None else None
