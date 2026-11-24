"""Strategy registry (INTERFACES.md §6): one FamilySpec per family.

The registry is data plus small pure helpers; ``openable`` is the single place
that decides which families may open (wave, flag allow-list, stage).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from stock_agent.options_families import LEGACY_FAMILIES, WAVE, Family, Role, Stage, View
from stock_agent.options_settings import OptionsSettings
from stock_agent.options_structs import LegSpec
from stock_agent.options_tables import EXITS, PROMOTED_BPS, SELECTION, ExitRule, SelectionRule

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FamilySpec:
    family: Family
    wave: int
    role: Role
    views: frozenset[View]
    credit: bool
    legs: int
    min_options_level: int
    needs_greeks: bool
    needs_event: bool
    needs_equity_link: bool
    authority: Literal["equity_thesis", "desk_proof"]
    min_conviction: int | None
    selection: SelectionRule | None  # None = legacy policy (OptionsSettings) drives selection
    exits: ExitRule | None  # None = legacy exit_reason
    per_trade_max_loss_bps: int
    version: int = 1

    @property
    def legacy(self) -> bool:
        return self.family in LEGACY_FAMILIES

    @property
    def policy_version(self) -> str:
        return f"fam/{self.family.value}@{self.version}"


def _spec(f: Family, role: Role, views: set[View], *, credit: bool, legs: int, level: int, greeks: bool = False,
          event: bool = False, link: bool = False, authority: str = "desk_proof", conviction: int | None = None,
          legacy: bool = False) -> FamilySpec:
    return FamilySpec(
        family=f, wave=WAVE[f], role=role, views=frozenset(views), credit=credit, legs=legs,
        min_options_level=level, needs_greeks=greeks, needs_event=event, needs_equity_link=link,
        authority=authority, min_conviction=conviction,  # type: ignore[arg-type]
        selection=None if legacy else SELECTION.get(f), exits=None if legacy else EXITS.get(f),
        per_trade_max_loss_bps=PROMOTED_BPS.get(f, 0))


B, S = View.BULLISH, View.BEARISH
REGISTRY: Mapping[Family, FamilySpec] = {s.family: s for s in (
    _spec(Family.LONG_CALL, Role.DIRECTIONAL, {B}, credit=False, legs=1, level=2,
          authority="equity_thesis", conviction=9, legacy=True),
    _spec(Family.LONG_PUT, Role.DIRECTIONAL, {S}, credit=False, legs=1, level=2,
          authority="equity_thesis", conviction=9, legacy=True),
    _spec(Family.CALL_DEBIT_SPREAD, Role.DIRECTIONAL, {B}, credit=False, legs=2, level=3,
          authority="equity_thesis", conviction=8, legacy=True),
    _spec(Family.PUT_DEBIT_SPREAD, Role.DIRECTIONAL, {S}, credit=False, legs=2, level=3,
          authority="equity_thesis", conviction=8, legacy=True),
    _spec(Family.PUT_CREDIT_SPREAD, Role.INCOME, {B}, credit=True, legs=2, level=3, greeks=True),
    _spec(Family.CALL_CREDIT_SPREAD, Role.INCOME, {S}, credit=True, legs=2, level=3, greeks=True),
    _spec(Family.IRON_CONDOR, Role.INCOME, {View.RANGE}, credit=True, legs=4, level=3, greeks=True),
    _spec(Family.LONG_STRADDLE, Role.VOLATILITY, {View.LONG_VOL}, credit=False, legs=2, level=3, greeks=True),
    _spec(Family.LONG_STRANGLE, Role.VOLATILITY, {View.LONG_VOL}, credit=False, legs=2, level=3, greeks=True),
    _spec(Family.PROTECTIVE_PUT, Role.HEDGE, {View.PROTECT}, credit=False, legs=1, level=2, link=True),
    _spec(Family.INDEX_PUT_HEDGE, Role.HEDGE, {View.PROTECT}, credit=False, legs=2, level=3),
    # wave 2/3: registered so adoption and cards know the names; openable() never returns them
    _spec(Family.IRON_BUTTERFLY, Role.INCOME, {View.RANGE}, credit=True, legs=4, level=3, greeks=True),
    _spec(Family.CASH_SECURED_PUT, Role.OVERLAY, {B}, credit=True, legs=1, level=1, greeks=True, link=True),
    _spec(Family.COVERED_CALL, Role.OVERLAY, {View.RANGE}, credit=True, legs=1, level=1, greeks=True, link=True),
    _spec(Family.COLLAR, Role.OVERLAY, {View.PROTECT}, credit=False, legs=2, level=1, greeks=True, link=True),
    _spec(Family.CALENDAR, Role.VOLATILITY, {View.RANGE}, credit=False, legs=2, level=3, greeks=True),
    _spec(Family.DIAGONAL, Role.DIRECTIONAL, {B, S}, credit=False, legs=2, level=3, greeks=True),
    _spec(Family.CUSTOM, Role.DIRECTIONAL, set(), credit=False, legs=4, level=3),
)}

OPENABLE_WAVES = frozenset({1})


def spec(f: Family | str) -> FamilySpec:
    return REGISTRY[Family(f)]


def openable(settings: OptionsSettings, *, stage_of: Callable[[Family], Stage | str] | None = None) -> list[Family]:
    """Families that may open now: wave 1, on the flag allow-list, not paused or killed.
    The legacy four need no flag beyond the allow-list; every other family needs OPTIONS_ENGINE_V2."""
    out: list[Family] = []
    for name in settings.families:
        try:
            f = Family(name)
        except ValueError:
            logger.warning("OPTIONS_FAMILIES lists unknown family %r; ignored", name)
            continue
        sp = REGISTRY[f]
        if sp.wave not in OPENABLE_WAVES:
            continue
        if not sp.legacy and not settings.engine_v2:
            continue
        stage = Stage(stage_of(f)) if stage_of else Stage.PROBATION
        if stage in (Stage.PAUSED, Stage.KILLED):
            continue
        out.append(f)
    return out


def _is_call(leg: LegSpec) -> bool:
    return leg.type.lower() in {"call", "c"}


def classify(legs: Sequence[LegSpec], *, shares_free: int = 0) -> tuple[Family, View | None]:
    """Family of a set of legs (adoption and checks). Unrecognised shapes are CUSTOM."""
    n = len(legs)
    if n == 0:
        return Family.CUSTOM, None
    exps = {leg.expiry for leg in legs}
    if any(leg.ratio != 1 for leg in legs):
        return Family.CUSTOM, None
    if len(exps) > 1:
        if n == 2 and legs[0].type == legs[1].type and {leg.side for leg in legs} == {"buy", "sell"}:
            near = min(legs, key=lambda x: x.expiry)
            far = max(legs, key=lambda x: x.expiry)
            if near.side == "sell" and far.side == "buy":
                return (Family.CALENDAR if near.strike == far.strike else Family.DIAGONAL), None
        return Family.CUSTOM, None
    calls = sorted((x for x in legs if _is_call(x)), key=lambda x: x.strike)
    puts = sorted((x for x in legs if not _is_call(x)), key=lambda x: x.strike)
    if n == 1:
        leg = legs[0]
        if leg.side == "buy":
            return (Family.LONG_CALL, View.BULLISH) if _is_call(leg) else (Family.LONG_PUT, View.BEARISH)
        if _is_call(leg) and shares_free >= 100:
            return Family.COVERED_CALL, View.RANGE
        if not _is_call(leg):
            return Family.CASH_SECURED_PUT, View.BULLISH
        return Family.CUSTOM, None
    if n == 2 and len(calls) == 1 and len(puts) == 1:
        if calls[0].side == puts[0].side == "buy":
            if calls[0].strike == puts[0].strike:
                return Family.LONG_STRADDLE, View.LONG_VOL
            if puts[0].strike < calls[0].strike:
                return Family.LONG_STRANGLE, View.LONG_VOL
        return Family.CUSTOM, None
    if n == 2 and len(calls) == 2 and calls[0].side != calls[1].side:
        lo, hi = calls
        return (Family.CALL_DEBIT_SPREAD, View.BULLISH) if lo.side == "buy" else (Family.CALL_CREDIT_SPREAD, View.BEARISH)
    if n == 2 and len(puts) == 2 and puts[0].side != puts[1].side:
        lo, hi = puts
        return (Family.PUT_DEBIT_SPREAD, View.BEARISH) if hi.side == "buy" else (Family.PUT_CREDIT_SPREAD, View.BULLISH)
    if n == 4 and len(calls) == 2 and len(puts) == 2:
        pl, ps = puts
        cs, cl = calls
        if (pl.side, ps.side, cs.side, cl.side) == ("buy", "sell", "sell", "buy") and ps.strike <= cs.strike:
            return (Family.IRON_BUTTERFLY if ps.strike == cs.strike else Family.IRON_CONDOR), View.RANGE
    return Family.CUSTOM, None
