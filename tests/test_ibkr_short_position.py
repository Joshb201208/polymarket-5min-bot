"""The durable short_position latch (Risk S4, 29 Dec 2026).

A negative (short) stock position on the live account latches "short_position" before
its one page. Entry-only: every BUY is refused (nothing ever tries to cover); exits,
stops and own cancels on other holdings still go. A restart, a reconnect or a later
flat reading keeps it; only an operator clears it.
Positions (the position callback and its pos field):
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/positions
That page does not state that a negative pos is a short; this latch treats any negative
stock quantity as one (fail closed), as the repo already does.

Synthetic accounts only (U0000001).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.ports import MemoryOrderStore
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture (the health marker)

AT = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ the store


@pytest.mark.parametrize("kind", ["sqlite", "memory"])
def test_the_short_position_latch_is_insert_once_and_cleared_only_by_a_named_operator(tmp_path, kind):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3") if kind == "sqlite" else MemoryOrderStore()
    try:
        assert s.short_position_open() == []
        assert s.latch_short_position("short_position:t1", "short stock position: QQQX", at=AT) is True
        assert s.latch_short_position("short_position:t1", "again", at=AT) is False
        assert s.short_position_open() == [("short_position:t1", "short stock position: QQQX", AT.isoformat())]
        with pytest.raises(ValueError):
            s.clear_short_position(by=" ", at=AT)
        assert s.short_position_open()
        assert s.clear_short_position(by="operator", at=AT) == 1
        assert s.short_position_open() == []
        assert s.spend_negative_open() == [] and s.foreign_open() == []     # its own kind
    finally:
        if kind == "sqlite":
            s.close()


def test_the_short_position_latch_survives_a_restart(tmp_path):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    s.latch_short_position("short_position:t1", "short stock position: QQQX", at=AT)
    s.close()
    again = SqliteOrderStore(tmp_path / "orders.sqlite3")
    try:
        assert len(again.short_position_open()) == 1
    finally:
        again.close()


# ------------------------------------------------------------------ the bot (live)


def _bot(tmp_path, short_qty, alerts):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import LIVE, make, own_lot, stock

    ib, c = make()
    c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    rows_at_page = []
    c.session.alert = lambda *a: (alerts.append(a), rows_at_page.append(c.orders.short_position_open()))
    own_lot(c, ib, 2)                                          # 2 own SPYX (exits are real)
    if short_qty:
        ib.positions.append(Position(LIVE, stock("QQQX"), short_qty, 50.0))
    return ib, c, rows_at_page


def test_a_short_stock_position_latches_durably_entry_only_until_an_operator_clears_it(tmp_path):
    from stock_agent.broker import BrokerError
    from tests.test_ibkr_equity import connected, req, run, sell

    def pages(alerts):
        return [a for a in alerts if a[1] == "IBKR short stock position"]

    async def go():
        alerts = []
        ib, c, rows_at_page = _bot(tmp_path, -3, alerts)
        await connected(c)
        latched = c.orders.short_position_open()
        assert len(latched) == 1 and latched[0][1] == "short stock position: QQQX", latched
        assert len(pages(alerts)) == 1 and rows_at_page[0], (alerts, rows_at_page)   # written before the page
        assert "short_position" in c.session.entry_blocks
        with pytest.raises(BrokerError):
            await c.submit_order(req(client_order_id="sa-open-1"))
        stop = await c.submit_order(sell(1, cid="sa-stop-1", typ="stop", time_in_force="gtc"))
        await c.cancel_order(stop.id)                          # other holdings: stop, cancel, exit go
        await c.submit_order(sell(1, cid="sa-exit-1"))
        assert len(ib.placed) == 2 and ib.cancelled
        assert all(o.action == "SELL" for _c, o in ib.placed)    # nothing ever tries to cover
        c.skip += 6
        await c.get_account()                                  # still short: no second row, no second page
        assert len(c.orders.short_position_open()) == 1 and len(pages(alerts)) == 1
        await c.aclose()

        alerts2 = []
        ib2, c2, _ = _bot(tmp_path, 0, alerts2)                # restart, flat reading
        await connected(c2)
        gap = c2.session.entry_blocks.get("account_proof", "")
        assert c2.session.permit is None and "short_position latched" in gap, c2.session.entry_blocks
        with pytest.raises(BrokerError):
            await c2.submit_order(req(client_order_id="sa-open-2"))
        with pytest.raises(ValueError):
            c2.clear_short_position(by=" ")
        assert c2.clear_short_position(by="operator") == 1
        c2.skip += 6
        await c2.get_account()
        assert c2.session.permit is not None, c2.session.entry_blocks
        await c2.aclose()
    run(go())


def test_an_unreadable_short_position_latch_refuses_entries(tmp_path):
    from tests.test_ibkr_equity import connected, run

    async def go():
        ib, c, _ = _bot(tmp_path, 0, [])

        def broken():
            raise OSError("disk")
        c.orders.short_position_open = broken
        await connected(c)
        assert c.session.permit is None
        assert "short_position latched (OSError)" in c.session.entry_blocks.get("account_proof", "")
        await c.aclose()
    run(go())


def test_a_paper_short_is_not_latched(tmp_path):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import make, run, stock

    async def go():
        ib, c = make(accounts=("DU0000001",), pin="DU0000001", allow=False)
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        ib.positions = [Position("DU0000001", stock("QQQX"), -3, 50.0)]
        await c.connect()
        await c._positions()
        assert c.orders.short_position_open() == [] and "short_position" not in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_stage2_snapshot_is_held_by_a_short_and_by_the_durable_latch(tmp_path):
    from stock_agent.ibkr import stage2_risk
    from tests.test_ibkr_equity import connected, run

    async def go(short_qty, latched):
        ib, c, _ = _bot(tmp_path / f"{short_qty}{latched}", short_qty, [])
        if latched:
            c.orders.latch_short_position("short_position:t", "short stock position: QQQX", at=AT)
        await connected(c)
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    for short_qty, latched in ((-3, False), (0, True)):
        snap = run(go(short_qty, latched))
        assert any("short_position latched" in g for g in snap.gaps), snap.gaps
