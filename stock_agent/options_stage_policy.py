"""Apply R6 risk-reducing decisions. Learning outcomes never grant more risk."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from math import isfinite

from stock_agent.options_families import Family
from stock_agent.options_reporting import R6_MAX_LOSS_BREACH_MULT

REVIEW_PAUSE_SESSIONS = 5
_REVIEW = "r6_weekly_review"
_BUG = "r6_certified_max_loss"
_RELEASED = "r6_review_pause_released"
_BUG_KEY = "options.r6.applied_max_loss_breaches"
_COHORT_KEY = "options.r6.applied_performance_cohorts"
_ACK_KEY = "options.r6.acknowledged_breach_ids"


def acknowledged_breach_ids(ledger) -> tuple[str, ...]:
    raw = ledger.store.kv_get(_ACK_KEY, [])
    return tuple(x for x in raw if isinstance(x, str)) if isinstance(raw, list) else ()


def _underlying_cut(row: Mapping) -> dict | None:
    evidence = row.get("evidence")
    if not isinstance(evidence, Mapping):
        return None
    saved = evidence.get("prior_cut")
    if isinstance(saved, dict) and isinstance(saved.get("evidence"), dict) and isinstance(saved.get("rule_text"), str):
        return saved
    if (row.get("stage") == "demoted" or evidence.get("pending_cut") is True
            or (row.get("decided_by") == _REVIEW and evidence.get("verdict") == "CUT")):
        return {"rule_text": row["rule_text"], "evidence": {**evidence, "pending_cut": True}}
    return None


def _fifth_close(calendar, review_day: date) -> datetime | None:
    day = review_day
    for _ in range(REVIEW_PAUSE_SESSIONS):
        session = calendar.next_session(day)
        if session is None or session.date <= day or session.closes_at.tzinfo is None:
            return None
        day = session.date
    return session.closes_at if calendar.trading_days_between(review_day, day) == REVIEW_PAUSE_SESSIONS else None


def release_review_pauses(ledger, calendar, now: datetime) -> None:
    # The local operator tool may write concurrently. Never release a stale stage decision.
    with ledger.store.transaction():
        _release_review_pauses(ledger, calendar, now)


def _release_review_pauses(ledger, calendar, now: datetime) -> None:
    for family, row in ledger.family_stage_decisions().items():
        evidence = row["evidence"]
        if (row["stage"] != "paused" or row["decided_by"] != _REVIEW or not isinstance(evidence, Mapping)
                or evidence.get("verdict") != "PAUSE"):
            continue
        try:
            review_day = date.fromisoformat(evidence["review_date"])
            saved = evidence.get("resume_after")
            refreshed = _fifth_close(calendar, review_day)
            after = refreshed or (datetime.fromisoformat(saved) if saved else None)
        except (KeyError, TypeError, ValueError):
            continue
        if after is None or after.tzinfo is None or review_day >= after.date():
            continue
        if now >= after:
            # A prior CUT remains at probation and retains its original operator/audit marker.
            prior_cut = _underlying_cut(row)
            ledger.set_family_stage(
                family, "probation",
                prior_cut["rule_text"] if prior_cut else "R6: five full exchange sessions completed; probation only.",
                {**(prior_cut["evidence"] if prior_cut else evidence), "resumed_after": after.isoformat()},
                decided_by=_REVIEW if prior_cut else _RELEASED,
            )
        elif refreshed is not None and saved != after.isoformat():
            # Persist the first available trusted schedule (or a broker calendar correction).
            ledger.set_family_stage(family, "paused", row["rule_text"], {**evidence, "resume_after": after.isoformat()},
                                    decided_by=_REVIEW)


def apply_weekly_stage_decisions(ledger, calendar, day: date, score: Mapping) -> None:
    with ledger.store.transaction():
        _apply_weekly_stage_decisions(ledger, calendar, day, score)


def _apply_weekly_stage_decisions(ledger, calendar, day: date, score: Mapping) -> None:
    decisions = ledger.family_stage_decisions()
    cohorts = ledger.store.kv_get(_COHORT_KEY, {})
    for family, card in score.get("families", {}).items():
        if family not in Family._value2member_map_ or not isinstance(card, Mapping):
            continue
        verdict = card.get("performance_verdict")
        if verdict not in {"CUT", "PAUSE"}:
            continue
        current = decisions.get(family, {})
        old = current.get("evidence", {})
        if not isinstance(old, Mapping):
            old = {}
        rule = card.get("performance_plain_reason")
        stats = card.get("evidence")
        if not isinstance(rule, str) or not rule or not isinstance(stats, Mapping):
            continue
        proved_trigger = (
            stats.get("expectancy_pause_triggered") is True or stats.get("hedge_pause_triggered") is True
        ) if verdict == "PAUSE" else stats.get("cut_triggered") is True
        if not proved_trigger:
            continue
        cohort = stats.get("trailing_8_ids" if verdict == "PAUSE" else "trailing_15_ids")
        if not isinstance(cohort, (list, tuple)) or len(cohort) != (8 if verdict == "PAUSE" else 15):
            continue
        if any(not isinstance(sid, str) or not sid for sid in cohort) or len(set(cohort)) != len(cohort):
            continue
        evidence = {**card, "verdict": verdict, "decision_structure_ids": list(cohort), "review_date": day.isoformat()}
        if current.get("stage") in {"demoted", "paused", "killed"}:
            continue  # Never replace a stronger existing hold or extend a live timer.
        key = f"{family}:{verdict}"
        if (
            cohorts.get(key) == list(cohort)
            or (current.get("decided_by") in {_REVIEW, _RELEASED} and old.get("verdict") == verdict
                and old.get("decision_structure_ids") == list(cohort))
        ):
            continue  # A replay or unchanged cohort cannot re-arm a completed pause.
        if verdict == "PAUSE":
            after = _fifth_close(calendar, day)
            evidence["resume_after"] = after.isoformat() if after is not None else None
            if prior_cut := _underlying_cut(current):
                evidence["prior_cut"] = prior_cut
        ledger.set_family_stage(
            family, "paused" if verdict == "PAUSE" else "probation", rule, evidence, decided_by=_REVIEW,
        )
        cohorts[key] = list(cohort)
        ledger.store.kv_set(_COHORT_KEY, cohorts)


def apply_certified_loss_holds(ledger, rows, *, on_bug) -> None:
    """Rows must carry a certified planned loss and a proved realised exit amount."""
    seen = set(ledger.store.kv_get(_BUG_KEY, []))
    for row in rows:
        family, structure_id = row["family"], row["structure_id"]
        if (family not in Family._value2member_map_ or not structure_id
                or row.get("fill_provenance") not in {"activity", "order_record"}):
            continue
        ceiling, actual = row["certified_max_loss_usd"], row["realised_usd"]
        if not (isinstance(ceiling, (float, int)) and isinstance(actual, (float, int))
                and isfinite(ceiling) and isfinite(actual) and ceiling > 0
                and actual < -R6_MAX_LOSS_BREACH_MULT * ceiling):
            continue
        with ledger.store.transaction():
            if structure_id in acknowledged_breach_ids(ledger):
                continue  # A queued alert is not proof of an explicit override.
            _record_certified_hold(ledger, family, structure_id, row)
        if structure_id not in seen and on_bug(family, structure_id):
            seen.add(structure_id)
            ledger.store.kv_set(_BUG_KEY, sorted(seen))


def _record_certified_hold(ledger, family, structure_id, row) -> None:
    current = ledger.family_stage_decisions().get(family, {})
    manual_hold = current.get("stage") == "paused" and current.get("decided_by") not in {_REVIEW, _BUG}
    current_evidence = current.get("evidence", {})
    already_held = set()
    if current.get("decided_by") == _BUG and isinstance(current_evidence, Mapping):
        already_held.update(current_evidence.get("breach_ids", ()))
        if current_evidence.get("structure_id"):
            already_held.add(current_evidence["structure_id"])
    if current.get("stage") == "killed" or manual_hold or structure_id in already_held:
        return
    evidence = dict(row)
    evidence["breach_ids"] = sorted({*already_held, structure_id})
    if prior_cut := _underlying_cut(current):
        evidence.update(pending_cut=True, prior_cut=prior_cut)
    ledger.set_family_stage(
        family, "paused", f"R6 suspected bug: {structure_id} exceeded 1.05× certified maximum loss.",
        evidence, decided_by=_BUG,
    )
