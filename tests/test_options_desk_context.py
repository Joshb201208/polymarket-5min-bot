"""Synthetic broker marks and real SQLite for production R3 observations."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.ledger import BookSnapshot, OptionLeg
from stock_agent.market_calendar import ET, Session
from stock_agent.options_book import KvOptionsStore
from stock_agent.options_desk_context import DeskContextService, DeskContextUnavailable
from stock_agent.options_desk_schedule import CapitalLock
from stock_agent.options_policy import ContractQuote, parse_occ
from tests.options_ledger_support import EXP, T0, make_store, open_filled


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


def test_missed_close_does_not_fabricate_pnl(desk):
    read(desk)
    desk.now += timedelta(days=1)
    with pytest.raises(DeskContextUnavailable, match="checkpoint invalid"):
        read(desk)
    assert not desk.service.close_session(desk.now, snapshot=snapshot(desk.now))
