"""Production R3 inputs. Network reads precede the shared account capital lock."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, NamedTuple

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
        if not priced:
            return PreparedDeskRisk(positions, ())
        day = now.astimezone(ET).date()
        names = tuple(dict.fromkeys(row.underlying for row in priced))
        contracts = sorted({leg.symbol for row in priced for leg in row.legs})
        quotes, *spots = await asyncio.gather(
            self.options()._quotes(contracts), *(self.spot(symbol) for symbol in names),
        )
        spot_by_symbol = dict(zip(names, spots, strict=True))
        quotes = {symbol: replace(quote, grade=self.quote_grade) for symbol, quote in quotes.items()}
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
            assignment = sum(
                (abs(leg.shares) * (leg.strike if leg.right == "put" else leg.spot * Decimal("1.20"))
                 for leg in risk_legs if credit and leg.contracts < 0), ZERO,
            )
            known, event = (True, None) if sym in {"SPY", "QQQ", "IWM"} else (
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
                assignment, spanning, earnings_eligible, risk_legs, earnings_loss,
            ))
        return PreparedDeskRisk(positions, tuple(packages))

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

    def _brake(self, now: datetime, day: date, snapshot: Any, cumulative: Decimal, *, closing: bool, observe: bool):
        raw, checkpoint = self.ledger.load_desk_brake()
        state = BrakeState.from_record(raw) if raw is not None else BrakeState()
        inception = checkpoint is None
        if inception:
            if raw is not None:
                raise DeskContextUnavailable("desk P&L baseline unavailable")
            # The account may already own options. Anchor at the first reconciled
            # broker mark; prior P&L isn't counted or reconstructed.
            baseline, index = _money(cumulative), 0
            checkpoint = {"date": day.isoformat(), "index": 0, "pnl": str(baseline), "closed": False}
        else:
            if (raw is None or not isinstance(checkpoint, Mapping)
                    or set(checkpoint) != {"date", "index", "pnl", "closed"}
                    or type(checkpoint["closed"]) is not bool or not isinstance(checkpoint["pnl"], str)):
                raise DeskContextUnavailable("desk P&L checkpoint invalid")
            last = date.fromisoformat(checkpoint["date"])
            past_index = checkpoint["index"]
            if type(past_index) is not int or past_index < 0:
                raise DeskContextUnavailable("desk P&L checkpoint invalid")
            baseline = _money(checkpoint["pnl"])
            if not checkpoint["closed"]:
                if state.closes or past_index != 0 or state.last_observed != 0 or last != day:
                    raise DeskContextUnavailable("initial desk P&L checkpoint invalid")
                index = 0
            else:
                if not state.closes or state.closes[-1].session != past_index:
                    raise DeskContextUnavailable("desk P&L checkpoint invalid")
                if last == day and closing:
                    return None, past_index  # immutable close, safe under retries/restarts
                previous = self.calendar.previous_session(day)
                if previous is None or previous.date != last:
                    raise DeskContextUnavailable("prior desk session close unavailable")
                index = past_index + 1
        pnl = cumulative - baseline
        profile = risk_profile_from_config(self.config)
        decision = observe_brake(state, session=index, pnl=pnl, equity=_money(snapshot.equity),
                                 profile=profile, closing=closing)
        if decision.reasons and decision.state == state and not decision.events and closing:
            raise DeskContextUnavailable("desk session close not accepted")
        if observe:
            stamp = now.isoformat()
            detail = {"session_index": index, "session_date": day.isoformat(), "desk_pnl": str(pnl)}
            events = [(name, stamp, detail) for name in decision.events]
            if inception:
                events.insert(0, ("desk_pnl_inception", stamp, {
                    **detail, "statement": "Desk P&L history starts at inception.",
                }))
            if closing:
                checkpoint = {"date": day.isoformat(), "index": index, "pnl": str(cumulative), "closed": True}
            self.ledger.save_brake(decision.state.to_record(), events, checkpoint=checkpoint)
        return decision, index

    def context(
        self, now: datetime, *, snapshot: Any, prepared: PreparedDeskRisk, exclude: str | None = None,
        observe: bool = True,
    ) -> DeskRiskContext:
        """No network I/O. Opening calls hold the shared lock through reservation."""
        day, next_day = self._session(now, snapshot, closing=False)
        positions = self._positions()
        if positions != prepared.positions or {p.sid for p in positions if p.sid != exclude} != {
            p.structure_id for p in prepared.packages
        }:
            raise DeskContextUnavailable("option inventory changed while pricing")
        if any(not leg.fresh(now) for package in prepared.packages for leg in package.stress_legs):
            raise DeskContextUnavailable("held option stress marks stale")
        unrealized = self._unrealized(snapshot, positions)
        realized, rows = self.ledger.desk_risk_totals(day, through=now)
        brake, index = self._brake(now, day, snapshot, realized + unrealized, closing=False, observe=observe)
        eligible = [(sid, loss) for sid, loss in rows if sid != exclude]
        manager = self.options()
        active = self.quote_grade == "realtime" and any(
            manager._stage(family) is Stage.ACTIVE for family in openable(manager.settings, stage_of=manager._stage)
        )
        return DeskRiskContext(
            day, next_day, prepared.packages, sum((loss for _, loss in eligible), ZERO), len(eligible),
            not active or brake.probation_only, brake,
            profile=risk_profile_from_config(self.config), session_index=index,
        )

    def close_session(self, now: datetime, *, snapshot: Any) -> bool:
        """Persist the verified exchange close; a missing close does not become zero P&L."""
        try:
            day, _ = self._session(now, snapshot, closing=True)
            unrealized = self._unrealized(snapshot, self._positions())
            realized, _ = self.ledger.desk_risk_totals(day, through=now)
            self._brake(now, day, snapshot, realized + unrealized, closing=True, observe=True)
        except (ArithmeticError, KeyError, LedgerError, TypeError, ValueError):
            return False
        return True

    async def close_session_guarded(self, now: datetime, *, snapshot: Any) -> bool:
        """Use the same lock order as openings; no network reads while either lock is held."""
        manager = self.options()
        async with manager._lock, manager._capital_lock_cm():
            current = self.clock()
            if now.astimezone(ET).date() != current.astimezone(ET).date():
                return False
            return self.close_session(current, snapshot=snapshot)
