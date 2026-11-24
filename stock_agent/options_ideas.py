"""Desk idea and entry proof types (INTERFACES.md §9).

Slice F produces these, slice G schedules them, and A's evaluator consumes them.
A proof never invents conviction: ``effective_conviction`` is only set for the
existing equity-thesis path.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

from stock_agent.options_families import Family, Role, View
from stock_agent.options_native_vol import NativeVolProof


class IdeaSource(StrEnum):
    EQUITY_RESEARCH = "equity_research"
    NEWS = "news"
    ORATS_SCAN = "orats_scan"
    UW_FLOW = "uw_flow"
    HEDGE = "hedge"
    OVERLAY = "overlay"
    RESCAN = "rescan"
    ADOPTED = "adopted"


class ProofKind(StrEnum):
    EQUITY_THESIS = "equity_thesis"
    VOL_RICH = "vol_rich"
    VOL_CHEAP = "vol_cheap"
    EVENT_VOL = "event_vol"
    HEDGE_BETA = "hedge_beta"
    PROTECT_LOT = "protect_lot"
    FLOW_PLUS_NEWS = "flow_plus_news"


# Sources that may only ever open one lot at the probation ceiling (plan R4).
PROBATION_ONLY_SOURCES: frozenset[IdeaSource] = frozenset({IdeaSource.UW_FLOW})

# Which families each proof kind may authorise (playbook_rules.md, F's _proof).
# FLOW_PLUS_NEWS is a corroboration label, never a family authority (R4).
KIND_FAMILIES: Mapping[ProofKind, frozenset[Family]] = {
    ProofKind.EQUITY_THESIS: frozenset({Family.LONG_CALL, Family.LONG_PUT,
                                        Family.CALL_DEBIT_SPREAD, Family.PUT_DEBIT_SPREAD}),
    ProofKind.VOL_RICH: frozenset({Family.PUT_CREDIT_SPREAD, Family.CALL_CREDIT_SPREAD, Family.IRON_CONDOR}),
    ProofKind.VOL_CHEAP: frozenset({Family.LONG_STRADDLE, Family.LONG_STRANGLE}),
    ProofKind.EVENT_VOL: frozenset({Family.LONG_STRADDLE, Family.LONG_STRANGLE}),
    ProofKind.HEDGE_BETA: frozenset({Family.INDEX_PUT_HEDGE}),
    ProofKind.PROTECT_LOT: frozenset({Family.PROTECTIVE_PUT}),
    ProofKind.FLOW_PLUS_NEWS: frozenset(),
}
# Every proof carries F's three base predicates; extras are corroboration only.
BASE_PREDICATES: frozenset[str] = frozenset({"policy_preview", "conflict_clear", "typed_authority"})
CORROBORATION_PREDICATES: frozenset[str] = frozenset({"material_news", "flow_plus_thesis", "flow_plus_news"})
# Typed evidence facts the engine checks for one rule (R10: the rich-vol proof used the
# ex-earnings IV pair). Never sufficient on their own.
EVIDENCE_PREDICATES: frozenset[str] = frozenset({"ex_earnings_iv_pair"})


@dataclass(frozen=True)
class EntryProof:
    kind: ProofKind
    version: int
    underlying: str
    view: View
    families: tuple[Family, ...]
    predicates: Mapping[str, bool]
    evidence_ids: tuple[str, ...]
    asof: datetime
    expires_at: datetime
    thesis_id: str | None = None
    effective_conviction: int | None = None
    position_id: str | None = None
    event_at: datetime | None = None
    native_vol: NativeVolProof | None = None


@dataclass(frozen=True)
class DeskIdea:
    idea_id: str
    source: IdeaSource
    underlying: str
    role: Role
    proof: EntryProof
    score: float
    nominated_at: datetime
    expires_at: datetime
    story_id: str | None = None
    family_hint: Family | None = None
    meta: Mapping[str, str] = field(default_factory=dict)


def idea_id_for(session: date, underlying: str, role: Role | str, family: Family | str | None, trigger: str) -> str:
    raw = f"{session.isoformat()}|{underlying.upper()}|{role}|{family or '*'}|{trigger}"
    return hashlib.sha1(raw.encode()).hexdigest()


def validate_proof(p: EntryProof, now: datetime) -> str | None:
    """None when the proof may authorise an open now, else a bounded reason code."""
    if now.tzinfo is None or p.asof.tzinfo is None or p.expires_at.tzinfo is None:
        return "naive_timestamp"
    if p.asof > now:
        return "proof_from_future"
    if now >= p.expires_at:
        return "proof_expired"
    if p.version < 1:
        return "proof_version"
    if not p.families:
        return "proof_no_family"
    if not p.predicates:
        return "proof_no_predicates"
    if not all(v is True for v in p.predicates.values()):
        return "proof_predicate_false"
    if not BASE_PREDICATES <= p.predicates.keys():
        return "proof_predicate_missing"
    if not p.predicates.keys() <= BASE_PREDICATES | CORROBORATION_PREDICATES | EVIDENCE_PREDICATES:
        return "proof_predicate_unknown"
    if "ex_earnings_iv_pair" in p.predicates and p.kind != ProofKind.VOL_RICH:
        return "proof_predicate_scope"
    if not p.evidence_ids:
        return "proof_no_evidence"
    if p.kind == ProofKind.EQUITY_THESIS:
        if p.effective_conviction is None or not p.thesis_id:
            return "proof_missing_thesis"
    elif p.effective_conviction is not None:
        return "proof_invented_conviction"
    if p.kind == ProofKind.PROTECT_LOT and not p.position_id:
        return "proof_missing_lot"
    if p.kind == ProofKind.EVENT_VOL and p.event_at is None:
        return "proof_missing_event"
    if not set(p.families) <= KIND_FAMILIES.get(p.kind, frozenset()):
        return "proof_family_not_authorised"
    native = p.native_vol
    if native is not None and (
        p.kind not in (ProofKind.VOL_CHEAP, ProofKind.VOL_RICH)
        or "ex_earnings_iv_pair" in p.predicates or native.symbol != p.underlying
        or native.calendar_id not in p.evidence_ids or not native.realtime_at <= p.asof < p.expires_at <= native.expires_at
        or not all(native.allows(f, now) for f in p.families)
    ):
        return "proof_native_vol_invalid"
    return None


def validate_idea(idea: DeskIdea, now: datetime) -> str | None:
    if idea.underlying.upper() != idea.proof.underlying.upper():
        return "idea_proof_underlying"
    if now >= idea.expires_at:
        return "idea_expired"
    if idea.family_hint is not None and idea.family_hint not in idea.proof.families:
        return "idea_family_not_proved"
    why = validate_proof(idea.proof, now)
    return why or source_corroboration(idea)


def source_corroboration(idea: DeskIdea) -> str | None:
    """News and flow ideas need the corroboration F attaches (R4); others need none."""
    p = idea.proof.predicates
    if idea.source == IdeaSource.NEWS and not p.get("material_news"):
        return "news_not_material"
    if idea.source == IdeaSource.UW_FLOW:
        if idea.proof.kind == ProofKind.EQUITY_THESIS:
            if not p.get("flow_plus_thesis"):
                return "flow_without_thesis"
        elif not (p.get("material_news") and p.get("flow_plus_news")):
            return "flow_without_news"
    return None
