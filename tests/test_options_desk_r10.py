"""R10 (lead ruling): earnings-spanning stock credit verticals, A side.

Synthetic shapes only. Entry is Mon 23 Nov 2026 10:00 ET on the fake NYSE calendar
(Thanksgiving Thu 26 Nov closed, Fri 27 Nov closes 13:00). Sessions after entry:
24, 25, 27, 30 Nov, 1, 2, 3 (7th), 4 Dec (8th). Admission counts sessions to the release
day. Every release timing (before the open, after the close, unknown) uses one exit
deadline: the regular close of the session before the release day. The exit is due from
the start of that session, so an unfilled exit has the whole session to retry.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stock_agent.options_book import Structure
from stock_agent.options_desk_engine import DeskHooks
from stock_agent.options_families import Family
from tests.test_options_desk_engine import DeskRisk, desk_manager, idea, orats


def run(coro):
    return asyncio.run(coro)


def _hooks(release):
    return DeskHooks(context=lambda now: "ctx", vol=orats, earnings=lambda s: (True, release),
                     dividends=lambda s: ())


def _idea(now, *, pair=True, **meta):
    i = idea(now)
    if pair:
        i.proof.predicates["ex_earnings_iv_pair"] = True
    if meta:
        i = type(i)(**{**i.__dict__, "meta": {**(i.meta or {}), **meta}})
    return i


def _open(world, tmp_path, release, **kw):
    risk = DeskRisk()
    m, _ = desk_manager(world, tmp_path, risk=risk, hooks=_hooks(release))
    now = world.clock.now()
    out = run(m.evaluate_idea(_idea(now, **kw), deadline=now + timedelta(seconds=10)))
    return m, risk, out


def _et(y, mo, d, h, mi=0):
    from zoneinfo import ZoneInfo

    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def test_release_on_the_seventh_session_is_refused(world, tmp_path):
    m, risk, out = _open(world, tmp_path, date(2026, 12, 3))
    assert not out.opened and "7 sessions" in out.reason and not risk.intents


def test_release_on_the_eighth_session_is_admitted_with_the_prior_close_cutoff(world, tmp_path):
    m, risk, out = _open(world, tmp_path, date(2026, 12, 4))
    assert out.opened, out.reason
    st = m.get(out.opened)
    assert st.earnings_date == "2026-12-04" and st.earnings_session_distance == 8
    assert datetime.fromisoformat(st.earnings_cutoff_at) == _et(2026, 12, 3, 16)  # Thu regular close
    intent = risk.intents[0]
    assert intent.option_earnings_date == date(2026, 12, 4)
    assert intent.option_earnings_session_distance == 8
    assert intent.option_event_exit_at == _et(2026, 12, 3, 16)
    assert intent.option_earnings_spanning is True  # the span stays visible to B's budget


@pytest.mark.parametrize("meta", [{}, {"credit_earnings_date": "2026-12-04"},
                                  {"credit_earnings_date": "2026-12-04",
                                   "credit_event_exit_at": "2026-12-03T21:00:00Z"}],
                         ids=["calendar_only", "nominated_date", "nominated_exit_agrees"])
def test_bmo_amc_and_unknown_timing_share_one_prior_session_deadline(world, tmp_path, meta):
    """The deadline does not depend on the time of day of the release: there is no field
    for it, and every route lands on the close of the session before the release day."""
    m, _, out = _open(world, tmp_path, date(2026, 12, 4), **meta)
    assert out.opened, out.reason
    assert datetime.fromisoformat(m.get(out.opened).earnings_cutoff_at) == _et(2026, 12, 3, 16)


def test_earlier_nominated_release_wins_over_the_calendar(world, tmp_path):
    m, _, out = _open(world, tmp_path, date(2026, 12, 10), credit_earnings_date="2026-12-03")
    assert not out.opened and "7 sessions" in out.reason


@pytest.mark.parametrize("meta,why", [
    ({"credit_earnings_date": "2026-12-04", "credit_event_exit_at": "2026-12-04T21:00:00Z"}, "not the pre-release"),
    ({"credit_event_exit_at": "2026-12-03T21:00:00Z"}, "without a nominated date"),
    ({"credit_earnings_date": "2026-12-04", "credit_event_exit_at": "2026-12-03T16:00:00"}, "no timezone"),
    ({"credit_earnings_date": "soon"}, "malformed"),
])
def test_inconsistent_nominations_are_refused(world, tmp_path, meta, why):
    m, _, out = _open(world, tmp_path, date(2026, 12, 4), **meta)
    assert not out.opened and why in out.reason


def test_missing_ex_earnings_iv_pair_is_refused(world, tmp_path):
    m, _, out = _open(world, tmp_path, date(2026, 12, 4), pair=False)
    assert not out.opened and "ex-earnings IV pair" in out.reason


def test_unknown_earnings_evidence_is_refused(world, tmp_path):
    hooks = DeskHooks(context=lambda now: "ctx", vol=orats, earnings=lambda s: (False, None), dividends=lambda s: ())
    m, _ = desk_manager(world, tmp_path, hooks=hooks)
    now = world.clock.now()
    out = run(m.evaluate_idea(_idea(now), deadline=now + timedelta(seconds=10)))
    assert not out.opened and "calendar unknown" in out.reason

    def boom(s):
        raise RuntimeError("calendar down")

    m._desk = DeskHooks(context=lambda now: "ctx", vol=orats, earnings=boom, dividends=lambda s: ())
    out = run(m.evaluate_idea(_idea(now), deadline=now + timedelta(seconds=10)))
    assert not out.opened and "calendar unknown" in out.reason


def test_release_after_expiry_is_not_r10(world, tmp_path):
    m, risk, out = _open(world, tmp_path, date(2027, 1, 28))
    assert out.opened, out.reason
    st = m.get(out.opened)
    assert st.earnings_date is None and st.earnings_cutoff_at is None
    assert risk.intents[0].option_event_exit_at is None


def test_half_day_before_release_gives_the_early_close(world, tmp_path):
    """Entry Mon 16 Nov; release Mon 30 Nov is the 9th session; the prior session is the
    Fri 27 Nov half-day, so the cutoff is 13:00 ET, not 16:00."""
    m, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 11, 30)))
    assert m._session_close_before(date(2026, 11, 30)) == _et(2026, 11, 27, 13)
    now = _et(2026, 11, 16, 10)
    r10, why = m._r10_admission(_idea(now), SimpleNamespace(expiry=date(2026, 12, 24)), now, True, date(2026, 11, 30))
    assert why is None and r10["sessions"] == 9 and r10["cutoff"] == _et(2026, 11, 27, 13)


def _held(m, release, cutoff):
    st = Structure(id="s1", underlying="AAA", strategy="put_credit_spread", direction="bullish",
                   expiry="2026-12-24", family="put_credit_spread", legs=[], qty=1)
    st.earnings_date = release.isoformat()
    st.earnings_cutoff_at = cutoff.isoformat()
    return st


def test_exit_is_due_from_the_start_of_the_cutoff_session_not_the_bell(world, tmp_path):
    m, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 12, 4)))
    st = _held(m, date(2026, 12, 4), _et(2026, 12, 3, 16))
    assert run(m._r10_deadline(st, _et(2026, 12, 2, 15, 59), True, date(2026, 12, 4))) is False
    assert run(m._r10_deadline(st, _et(2026, 12, 3, 9, 31), True, date(2026, 12, 4))) is True
    assert not m.alerts.sent if hasattr(m.alerts, "sent") else True
    assert run(m._r10_deadline(st, _et(2026, 12, 3, 16, 1), True, date(2026, 12, 4))) is True  # breach


def test_breach_after_cutoff_sends_a_critical_alert(world, tmp_path):
    m, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 12, 4)))
    seen = []

    async def alert(level, title, body, key=None):
        seen.append((level, title, key))

    m._alert = alert
    st = _held(m, date(2026, 12, 4), _et(2026, 12, 3, 16))
    assert run(m._r10_deadline(st, _et(2026, 12, 3, 16, 1), True, date(2026, 12, 4))) is True
    assert seen and seen[0][0] == "critical" and "cutoff breached" in seen[0][1]


def test_calendar_revision_only_moves_the_cutoff_earlier(world, tmp_path):
    m, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 12, 4)))
    m._save = lambda: None
    st = _held(m, date(2026, 12, 4), _et(2026, 12, 3, 16))
    now = _et(2026, 11, 24, 10)
    run(m._r10_deadline(st, now, True, date(2026, 12, 10)))  # later: ignored
    assert st.earnings_date == "2026-12-04" and datetime.fromisoformat(st.earnings_cutoff_at) == _et(2026, 12, 3, 16)
    run(m._r10_deadline(st, now, True, date(2026, 12, 2)))  # earlier: adopted
    assert st.earnings_date == "2026-12-02" and datetime.fromisoformat(st.earnings_cutoff_at) == _et(2026, 12, 1, 16)
    run(m._r10_deadline(st, now, True, date(2026, 12, 4)))  # back later: never undone
    assert st.earnings_date == "2026-12-02" and datetime.fromisoformat(st.earnings_cutoff_at) == _et(2026, 12, 1, 16)


def test_earlier_revision_without_a_computable_close_latches_urgent(world, tmp_path):
    """B: if the new cutoff cannot be placed, a failed exit must stay urgent after restart."""
    m, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 12, 4)))
    m._save = lambda: None
    m._session_close_before = lambda d: None
    st = _held(m, date(2026, 12, 4), _et(2026, 12, 3, 16))
    now = _et(2026, 11, 24, 10)
    assert run(m._r10_deadline(st, now, True, date(2026, 12, 2))) is True
    assert st.earnings_date == "2026-12-02" and st.earnings_cutoff_at is None
    # the next cycle sees the same date (no revision) and must still be due
    assert run(m._r10_deadline(st, now, True, date(2026, 12, 2))) is True
    assert run(m._r10_deadline(st, now, False, None)) is True
    restored = Structure.from_dict(json.loads(json.dumps(asdict(st))))
    assert run(m._r10_deadline(restored, now, True, date(2026, 12, 2))) is True


@pytest.mark.parametrize("date_s,cut_s", [("2026-12-04", None), (None, "2026-12-03T21:00:00+00:00"),
                                          ("2026-12-04", "2026-12-03T16:00:00"), ("bad", "2026-12-03T21:00:00+00:00")])
def test_malformed_persisted_r10_fields_are_urgent(world, tmp_path, date_s, cut_s):
    m, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 12, 4)))
    st = Structure(id="s1", underlying="AAA", strategy="put_credit_spread", direction="bullish",
                   expiry="2026-12-24", family="put_credit_spread", legs=[], qty=1)
    st.earnings_date, st.earnings_cutoff_at = date_s, cut_s
    assert run(m._r10_deadline(st, _et(2026, 11, 24, 10), True, date(2026, 12, 4))) is True


def test_r10_fields_survive_a_restart_and_drive_the_event_exit(world, tmp_path):
    m, _, out = _open(world, tmp_path, date(2026, 12, 4))
    assert out.opened, out.reason
    m._save()
    m2, _ = desk_manager(world, tmp_path, hooks=_hooks(date(2026, 12, 4)), store=m.store)
    st = m2.get(out.opened)
    assert st.earnings_date == "2026-12-04" and st.earnings_session_distance == 8
    assert datetime.fromisoformat(st.earnings_cutoff_at) == _et(2026, 12, 3, 16)
    for day, due in ((date(2026, 11, 30), False), (date(2026, 12, 2), False), (date(2026, 12, 3), True)):
        now = _et(day.year, day.month, day.day, 9, 45)
        passed, deadline = run(m2._event_state(st, Family.PUT_CREDIT_SPREAD, now, day))
        assert deadline is due, day
