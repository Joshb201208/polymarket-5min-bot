"""Synthetic broker marks and real SQLite for production R3 observations."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.ledger import BookSnapshot, OptionLeg
from stock_agent.margin_capacity import MarginCapacity
from stock_agent.market_calendar import ET, MarketCalendar, Session
from stock_agent.options_book import KvOptionsStore
from stock_agent.options_desk_context import DeskContextService, DeskContextUnavailable
from stock_agent.options_desk_schedule import CapitalLock
from stock_agent.options_policy import ContractQuote, parse_occ
from tests.options_ledger_support import EXP, T0, make_store, open_filled
from tests.test_market_calendar import BrokerFixture


class Calendar:
    # Includes Thanksgiving and a real half-day to distinguish sessions from calendar days.
    sessions = tuple(date(2026, 11, day) for day in (23, 24, 25, 27, 30)) + tuple(
        date(2026, 12, day) for day in (1, 2, 3, 4, 7, 8)
    )

    def session_on(self, day):
        if day not in self.sessions:
            return None
        return Session(day, datetime.combine(day, time(9, 30), ET),
                       datetime.combine(day, time(13 if day.day == 27 else 16), ET))

    def previous_session(self, day):
        return self.session_on(max((x for x in self.sessions if x < day), default=None))

    def next_session(self, day):
        return self.session_on(min((x for x in self.sessions if x > day), default=None))

    def sessions_between(self, start, end):
        return tuple(self.session_on(day) for day in self.sessions if start <= day <= end)

    async def session_history(self, start, end):
        return self.sessions_between(start, end)


def snapshot(at, *legs):
    return BookSnapshot(
        at, "synthetic", D(100_000), D(95_000), D(0), D(0), D(0), None, D(95_000), (), tuple(legs), (), (),
        maintenance_margin=D(0), options_buying_power=D(95_000),
    )


@pytest.fixture
def desk(tmp_path):
    w = SimpleNamespace(now=T0, age=timedelta(), quotes_called=0)
    path = tmp_path / "desk.db"
    w.store, w.ledger = make_store(path, lambda: w.now)
    lock = CapitalLock()

    class Manager:
        _lock = asyncio.Lock()

        @asynccontextmanager
        async def _capital_lock_cm(self):
            async with lock:
                yield

        def live(self):
            return [row for row in KvOptionsStore(w.store).load()[0] if row.st.live]

        def commitments(self):
            return w.ledger.commitments()

        async def _quotes(self, contracts):
            assert not lock.locked()
            w.quotes_called += 1
            return {occ: ContractQuote(occ, spec.underlying, spec.expiry, spec.type, spec.strike,
                                       3.99, 4.01, w.now - w.age, iv=0.3)
                    for occ in contracts if (spec := parse_occ(occ)) is not None}

    async def spot(sym):
        assert not lock.locked()
        return SimpleNamespace(symbol=sym, price=100.0, at=w.now)

    manager = Manager()
    w.calendar = Calendar()

    def install():
        w.service = DeskContextService(config=SimpleNamespace(), options=lambda: manager, ledger=w.ledger,
                                       calendar=w.calendar, spot=spot, clock=lambda: w.now)

    def restart():
        w.store.close()
        w.store, w.ledger = make_store(path, lambda: w.now)
        install()

    w.restart = restart
    install()
    yield w
    w.store.close()


def read(w, *legs, exclude=None, observe=True):
    p = asyncio.run(w.service.prepare(w.now, exclude=exclude))
    return w.service.context(w.now, snapshot=snapshot(w.now, *legs), prepared=p, exclude=exclude, observe=observe)


def leg(occ, mark="4.0", cost="4.0"):
    return OptionLeg(occ, "AAA", "call", D(100), EXP, D(1), 100, D(cost), D(mark), True, D(mark) * 100)


def test_bootstrap_write_then_restart_and_exact_held_marks(desk):
    empty = read(desk, observe=False)
    assert empty.session_index == 0 and not empty.portfolio and desk.ledger.load_brake() is None
    assert read(desk).brake.state.last_rolling == 0
    sid = open_filled(desk.ledger, "long_call")
    fill = leg(desk.ledger.get(sid)["legs"][0]["contract"], mark="3.0")
    desk.restart()
    current = read(desk, fill)
    assert current.session_count == 1 and current.session_risk == D(400)
    assert current.brake.state.last_rolling == D(-100)
    assert current.portfolio[0].stress_legs[0].quote_at == desk.now
    assert current.portfolio[0].greeks.delta > 0
    assert desk.quotes_called == 1
    with pytest.raises(DeskContextUnavailable, match="inventory mismatch"):
        read(desk)
    desk.age = timedelta(minutes=3)
    with pytest.raises(DeskContextUnavailable, match="marks stale"):
        read(desk, fill)


def test_ibkr_opening_anchor_is_persisted_once_and_cannot_be_created_intraday(desk):
    desk.service.config = SimpleNamespace(BROKER="ibkr")
    opening = desk.calendar.session_on(desk.calendar.sessions[0]).opens_at
    capture = opening + timedelta(seconds=15)
    cap = MarginCapacity(capture, "USD", None, D(10_000), ready=True)
    account = replace(snapshot(opening), equity=D(10_000), margin_capacity=cap)
    anchor = desk.service.observe_session_start(capture, snapshot=account)
    assert anchor is not None and anchor.equity == D(10_000)
    desk.restart()
    desk.service.config = SimpleNamespace(BROKER="ibkr")
    assert desk.service._tier_anchor() == anchor
    later = capture + timedelta(minutes=1)
    revised = replace(account, as_of=later, equity=D(25_000), margin_capacity=replace(cap, at=later, equity=D(25_000)))
    assert desk.service.observe_session_start(later, snapshot=revised) == anchor
    next_start = desk.calendar.session_on(desk.calendar.sessions[1]).opens_at
    late = next_start + timedelta(minutes=15)
    late_snapshot = replace(revised, as_of=late, margin_capacity=replace(revised.margin_capacity, at=late))
    assert desk.service.observe_session_start(late, snapshot=late_snapshot) is None
    assert desk.service._tier_anchor() == anchor


def test_closed_risk_is_preserved_and_overnight_change_not_double_counted(desk):
    read(desk)
    sid = open_filled(desk.ledger, "long_call")
    occ = desk.ledger.get(sid)["legs"][0]["contract"]
    monday = desk.now.astimezone(ET).date()
    desk.now = desk.calendar.session_on(monday).closes_at + timedelta(seconds=5)
    assert asyncio.run(desk.service.close_session_guarded(desk.now, snapshot=snapshot(desk.now, leg(occ, "3.0"))))
    assert desk.service.close_session(desk.now, snapshot=snapshot(desk.now, leg(occ, "1.0")))
    desk.restart()
    desk.now += timedelta(hours=18)
    tuesday = read(desk, leg(occ, "2.0"))
    assert tuesday.session_count == 0 and tuesday.brake.state.last_rolling == D(-200)
    assert tuesday.brake.state.closes[-1].pnl == D(-100)
    cid = desk.ledger.prepare_order(sid, "close", -2.0, {})
    desk.ledger.order_submitted(cid, "synthetic-close")
    desk.ledger.order_terminal(cid, "filled", 1, -2.0, ["synthetic-close-fill"])
    tuesday_closed = read(desk)
    assert tuesday_closed.brake.state.last_rolling == D(-200)
    sid2 = open_filled(desk.ledger, "long_call")
    cid2 = desk.ledger.prepare_order(sid2, "close", -4.0, {})
    desk.ledger.order_submitted(cid2, "synthetic-close-2")
    desk.ledger.order_terminal(cid2, "filled", 1, -4.0, ["synthetic-close-fill-2"])
    assert read(desk).session_risk == D(400)
    assert read(desk, exclude=sid2).session_risk == D(0)


def test_r10_held_credit_budget_survives_restart_and_honors_revised_half_day(desk):
    sid = open_filled(desk.ledger, "put_credit_spread")
    store = KvOptionsStore(desk.store)

    def persist(event, cutoff):
        rows, cooldowns, meta = store.load()
        row = next(x for x in rows if x.id == sid)
        row.earnings_date = event
        row.earnings_cutoff_at = cutoff
        row.earnings_session_distance = 9
        row.certified_max_loss = 380.0  # worst certified rung, even after a better execution
        store.save(rows, cooldowns, meta)

    def package():
        prepared = asyncio.run(desk.service.prepare(desk.now))
        row, = prepared.packages
        assert row.earnings_spanning and row.earnings_loss == D(380) and row.max_loss == D(350)
        return row

    persist("2026-12-07", "2026-12-04T21:00:00+00:00")
    assert package().earnings_eligible
    desk.service.earnings = lambda _: (True, date(2026, 11, 30))
    assert not package().earnings_eligible  # earlier evidence supersedes the saved authority
    persist("2026-11-30", "2026-11-27T18:00:00+00:00")
    desk.restart()
    desk.service.earnings = lambda _: (True, date(2027, 1, 5))  # later feed cannot free the budget
    assert package().earnings_eligible
    desk.now = datetime(2026, 11, 27, 10, 0, tzinfo=ET)
    assert not package().earnings_eligible  # mandatory exit is due this half-day


def test_inventory_change_between_prepare_and_context_fails_closed(desk):
    p = asyncio.run(desk.service.prepare(desk.now))
    open_filled(desk.ledger, "long_call")
    with pytest.raises(DeskContextUnavailable, match="changed while pricing"):
        desk.service.context(desk.now, snapshot=snapshot(desk.now), prepared=p)
    with pytest.raises(DeskContextUnavailable, match="inventory mismatch"):
        read(desk)
    assert desk.ledger.load_brake() is None


def test_nonempty_genesis_counts_only_pnl_since_inception_and_survives_restart(desk):
    sid = open_filled(desk.ledger, "long_call")
    occ = desk.ledger.get(sid)["legs"][0]["contract"]
    first = read(desk, leg(occ, "2.00"))
    assert first.brake.state.last_rolling == D(0) and first.portfolio[0].structure_id == sid
    desk.restart()
    assert read(desk, leg(occ, "3.00")).brake.state.last_rolling == D(100)
    record, = desk.ledger.events()
    assert record["kind"] == "desk_pnl_inception"
    assert "Desk P&L history starts at inception." in record["detail_json"]


def test_loss_latches_and_releases_on_actual_sessions_across_restart(desk):
    read(desk)
    sid = open_filled(desk.ledger, "long_call", qty=20)
    occ = desk.ledger.get(sid)["legs"][0]["contract"]
    filled = replace(leg(occ, "0.5"), qty=D(20))
    decision = read(desk, filled).brake
    assert decision.state.last_rolling == D(-7000)
    assert decision.reasons == ("desk_session_loss", "desk_rolling_pause")
    for i, day in enumerate(Calendar.sessions[:7]):
        start = desk.calendar.session_on(day)
        desk.now = start.opens_at + timedelta(minutes=5)
        if i:
            current = read(desk, filled)
            assert current.session_index == i
            assert ("desk_rolling_pause" in current.brake.reasons) == (i <= 5)
        desk.now = start.closes_at + timedelta(seconds=1)
        assert desk.service.close_session(desk.now, snapshot=snapshot(desk.now, filled))
        desk.restart()
    assert current.brake.probation_only and not current.brake.reasons
    event_kinds = [row["kind"] for row in desk.ledger.events()]
    assert event_kinds.count("desk_session_loss_latched") == 1
    assert event_kinds.count("desk_rolling_pause_latched") == 1
    assert event_kinds.count("desk_rolling_pause_released") == 1


def test_open_context_recovers_first_missed_close_without_startup_job(desk):
    read(desk)
    desk.now += timedelta(days=1)
    provisional = read(desk, observe=False)
    assert provisional.session_index == 1 and not provisional.brake.reasons
    assert desk.service.last_recovery_line() is None
    persisted = read(desk)
    assert persisted == provisional
    assert desk.service.last_recovery_line() == "session close missed, gap booked on 2026-11-23"


@pytest.mark.parametrize(("mark", "loss", "probation", "paused"), [
    ("2.75", "-2500", False, False),
    ("2.00", "-4000", True, False),
    ("0.50", "-7000", True, True),
])
def test_startup_recovers_broker_half_day_after_holiday_and_uses_normal_brakes(
    desk, tmp_path, mark, loss, probation, paused,
):
    broker = BrokerFixture(desk.now, {day: "13:00" if day.day == 27 else "16:00" for day in Calendar.sessions})
    desk.calendar = MarketCalendar(broker, tmp_path / "broker-calendar.json", now=lambda: desk.now)
    desk.restart()
    asyncio.run(desk.calendar.refresh())
    read(desk)
    sid = open_filled(desk.ledger, "long_call", qty=20)
    occ = desk.ledger.get(sid)["legs"][0]["contract"]
    monday = desk.now.astimezone(ET).date()
    desk.now = desk.calendar.session_on(monday).closes_at + timedelta(seconds=5)
    assert desk.service.close_session(desk.now, snapshot=snapshot(desk.now, replace(leg(occ), qty=D(20))))
    half_day = date(2026, 11, 27)
    desk.now = broker.now = datetime.combine(half_day, time(12, 59), ET)
    asyncio.run(desk.calendar.refresh())
    assert desk.service._completed_session(desk.now).date == date(2026, 11, 25)
    desk.now = broker.now = datetime.combine(half_day, time(13, 1), ET)
    assert desk.service._completed_session(desk.now).date == half_day
    # Restart during the weekend; the half-day was the last completed exchange session.
    desk.now = broker.now = datetime(2026, 11, 28, 10, tzinfo=ET)
    asyncio.run(desk.calendar.refresh())
    desk.restart()
    bound = replace(leg(occ, mark), qty=D(20))
    assert not asyncio.run(desk.service.recover_missed_close(desk.now, snapshot=snapshot(desk.now)))  # mismatch
    assert desk.service.last_recovery_line() is None
    assert asyncio.run(desk.service.recover_missed_close(desk.now, snapshot=snapshot(desk.now, bound)))
    assert asyncio.run(desk.service.recover_missed_close(desk.now, snapshot=snapshot(desk.now, bound)))
    assert desk.service.last_recovery_line() == "session close missed, gap booked on 2026-11-27"
    raw = desk.ledger.load_brake()
    assert [(i, D(x)) for i, x in raw["closes"]] == [(0, D(0)), (1, D(0)), (2, D(0)), (3, D(loss))]
    assert raw["session_latched"] == 3
    event, = [row for row in desk.ledger.events() if row["kind"] == "desk_session_close_recovered"]
    assert json.loads(event["detail_json"])["missed_sessions"] == 3  # Tue, Wed, Fri, not Thu

    desk.now = broker.now = datetime(2026, 11, 30, 10, tzinfo=ET)
    asyncio.run(desk.calendar.refresh())
    current = read(desk, bound)
    assert current.session_index == 4 and current.brake.state.last_rolling == D(loss)
    assert current.brake.probation_only == probation
    assert current.brake.reasons == (("desk_rolling_pause",) if paused else ())
    if paused:
        assert current.brake.state.pause_through == 8


def test_gap_gain_cannot_hide_observed_loss_even_after_recovery_and_restart(desk):
    read(desk)
    sid = open_filled(desk.ledger, "long_call", qty=20)
    occ = desk.ledger.get(sid)["legs"][0]["contract"]
    assert read(desk, replace(leg(occ, "2.75"), qty=D(20))).brake.state.last_rolling == D(-2500)
    assert read(desk, replace(leg(occ, "4.50"), qty=D(20))).brake.state.last_rolling == D(1000)
    desk.restart()
    desk.now += timedelta(days=1)
    current = read(desk, replace(leg(occ, "4.60"), qty=D(20)))
    assert current.brake.state.last_rolling == D(-2500) and not current.brake.reasons
    event, = [row for row in desk.ledger.events() if row["kind"] == "desk_session_close_recovered"]
    detail = json.loads(event["detail_json"])
    assert D(detail["observed_gap_pnl"]) == D(1200) and D(detail["desk_pnl"]) == D(-2500)
    reduced = read(desk, replace(leg(occ, "4.55"), qty=D(20)))
    assert reduced.brake.state.last_rolling == D(-2600)  # starts at recovered mark, not the old mark


def test_gap_combines_realized_and_still_open_broker_pnl(desk):
    read(desk)
    first = open_filled(desk.ledger, "long_call", qty=10)
    second = open_filled(desk.ledger, "long_call", qty=20)
    occ = desk.ledger.get(second)["legs"][0]["contract"]
    desk.now += timedelta(days=1)
    cid = desk.ledger.prepare_order(first, "close", -2.0, {})
    desk.ledger.order_submitted(cid, "gap-realized")
    desk.ledger.order_terminal(cid, "filled", 10, -2.0, ["gap-evidence"])
    desk.now += timedelta(days=1)
    ctx = read(desk, replace(leg(occ, "1.50"), qty=D(20)))
    assert [(row.session, row.pnl) for row in ctx.brake.state.closes] == [(0, D(0)), (1, D(-7000))]
    assert ctx.brake.reasons == ("desk_rolling_pause",)
