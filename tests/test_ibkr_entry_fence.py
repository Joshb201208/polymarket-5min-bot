"""Lead ruling F6 (3 Dec 2026): the staged, durable write-ahead entry budget.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import dataclasses
import threading
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.entry_fence import FenceOrder, FenceRefused
from stock_agent.ibkr.orders_store import SqliteOrderStore
from stock_agent.ibkr.session import IbkrSettings
from tests.ibkr_mini_fake import Position
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, make, req, run, stock  # noqa: F401 - fixture

D = Decimal
AT = datetime(2026, 12, 3, tzinfo=timezone.utc)
DAY1, DAY2, DAY3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


def _fo(ref, *, stage=2, cost=1000, day=DAY1, qty=10, buy=True, sec="STK", ccy="USD"):
    return FenceOrder(ref=ref, stage=stage, buy=buy, sec_type=sec, currency=ccy,
                      qty=None if qty is None else D(qty), cost=None if cost is None else D(cost), ny_day=day)


async def _client(tmp_path=None, *, stage, positions=2):
    ib, c = make()
    if tmp_path is not None:
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="cash", entry_stage=stage)
    ib.positions = [Position(LIVE, stock(), positions, 40.0)] if positions else []
    assert await c.connect()
    await c.get_account()
    return ib, c


def _own_fill(ib, qty, exec_id):
    """The bot's last order fills and IBKR then shows the position (an own holding)."""
    t = ib._trades[-1]
    ib.fill(t, qty, 50.0, exec_id)
    ib.positions = [Position(LIVE, t.contract, qty, 50.0)]


def _exit(qty=1, cid="sa-exit-1"):
    return req(side="sell", qty=qty, position_intent="sell_to_close", client_order_id=cid)


# ------------------------------------------------------------------ stage selection

@pytest.mark.parametrize("raw,want", [(None, 1), ("", 1), ("1", 1), ("2", 2), ("3", 3), (" 2 ", 2),
                                      ("0", 1), ("4", 1), ("3.0", 1), ("two", 1), (3, 3)])
def test_f6_entry_stage_defaults_and_invalid_values_are_stage_1(raw, want):
    assert entry_fence.entry_stage(raw) == want
    env = {} if raw is None else {"IBKR_ENTRY_STAGE": str(raw)}
    assert IbkrSettings.from_config(None, env).entry_stage == want
    assert IbkrSettings().entry_stage == 1


# ------------------------------------------------------------------ stage 1: the probe

def test_f6_stage_1_sends_exactly_one_one_share_probe_even_across_a_restart(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=1)
        with pytest.raises(BrokerError, match="stage 1 allows only the one-share probe"):
            await c.submit_order(req(qty=2, client_order_id="sa-probe-0"))
        assert ib.placed == []
        await c.submit_order(req(qty=1, client_order_id="sa-probe-1"))
        assert len(ib.placed) == 1
        _own_fill(ib, 1, "0000f6.01")
        await c.submit_order(_exit())                                # exits are never fenced
        assert len(ib.placed) == 2
        await c.aclose()
        ib2, c2 = await _client(tmp_path, stage=1)                    # restart, same state DB
        with pytest.raises(BrokerError, match="probe was already sent"):
            await c2.submit_order(req(qty=1, client_order_id="sa-probe-2"))   # a new ref
        assert ib2.placed == []
        await c2.aclose()
    run(go())


# ------------------------------------------------------------------ stage 2 via the client

def test_f6_stage_2_refuses_an_order_over_1500_all_in_and_sends_one_under():
    async def go():
        ib, c = await _client(stage=2)
        with pytest.raises(BrokerError, match="per-order cap of 1500"):
            await c.submit_order(req(qty=30, limit_price=50.0, client_order_id="sa-big-1"))   # 1500 + fees
        assert ib.placed == [] and c.session.permit_spent == 0
        await c.submit_order(req(qty=20, limit_price=50.0, client_order_id="sa-ok-1"))
        assert len(ib.placed) == 1
        assert c.orders.fence_state()["day_usd"] > D(1000)
        await c.aclose()
    run(go())


def test_f6_stage_2_refuses_a_sell_that_is_not_a_reduction_of_our_own_ibkr_position():
    """IBKR shows 2 shares the bot did not buy: a caller's "sell_to_close" for them is not
    a reduction (own_net_qty is bounded by IBKR's positions and the journal), so at stage 2
    it is an opening sell and refused; a sell of shares the bot bought is an exit."""
    async def go():
        ib, c = await _client(stage=2, positions=2)
        with pytest.raises(BrokerError, match="opening longs only"):
            await c.submit_order(_exit(qty=1, cid="sa-exit-0"))
        assert ib.placed == []
        await c.submit_order(req(qty=2, client_order_id="sa-buy-2"))
        _own_fill(ib, 2, "0000f6.02")
        with pytest.raises(BrokerError, match="opening longs only|exceeds available"):
            await c.submit_order(_exit(qty=3, cid="sa-exit-3"))        # beyond IBKR's long
        assert len(ib.placed) == 1
        await c.submit_order(_exit(qty=2, cid="sa-exit-2"))
        assert len(ib.placed) == 2
        await c.aclose()
    run(go())


def test_f6_option_openings_need_stage_3():
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.entry_permit import EntryPermit

    for stage in (1, 2):
        c = SimpleNamespace(session=SimpleNamespace(permit=EntryPermit(1, 1, "cash", D(1000), 0.0, 1.0,
                                                                       options_today=frozenset())),
                            _stage=lambda s=stage: s)
        with pytest.raises(BrokerError, match="option openings need stage 3"):
            IbkrClient._option_entry_gate(c, "submit_raw_order", ["XSP261218P00500000"])


def test_f6_a_fence_write_failure_means_no_send_and_exits_still_go():
    async def go():
        ib, c = await _client(stage=2)
        await c.submit_order(req(qty=1, client_order_id="sa-f6-own"))
        _own_fill(ib, 1, "0000f6.03")
        ib.placed.clear()

        def broken(*a, **k):
            raise OSError("disk full")
        c.orders.fence_debit = broken
        with pytest.raises(BrokerError, match="budget not saved"):
            await c.submit_order(req(qty=1, client_order_id="sa-f6-wal"))
        assert ib.placed == [] and "sa-f6-wal" not in c.orders.open_intents()
        await c.submit_order(_exit())
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


def test_f6_an_unknown_ny_day_means_no_send():
    async def go():
        ib, c = await _client(stage=2)
        c.now = lambda: None                                          # clock unreadable
        with pytest.raises(BrokerError):
            await c.submit_order(req(qty=1, client_order_id="sa-f6-clock"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_f6_stage_3_is_not_fenced_by_the_stage_2_caps():
    async def go():
        ib, c = await _client(stage=3)
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-s3-1"))   # 5000 all-in
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ stage 2 counters (durable)

def test_f6_stage_2_day_cap_resets_only_on_a_forward_ny_day(tmp_path):
    s = SqliteOrderStore(tmp_path / "f.sqlite3")
    for i in range(3):
        s.fence_debit(_fo(f"sa-d1-{i}", cost=1000, day=DAY2), at=AT)
    with pytest.raises(FenceRefused, match="day cap"):
        s.fence_debit(_fo("sa-d1-x", cost=1, day=DAY2), at=AT)
    with pytest.raises(FenceRefused, match="went backwards"):
        s.fence_debit(_fo("sa-d0-x", cost=1, day=DAY1), at=AT)
    s.fence_debit(_fo("sa-d3-0", cost=1000, day=DAY3), at=AT)        # the next NY day
    st = s.fence_state()
    assert st["day"] == DAY3.isoformat() and st["day_usd"] == D(1000) and st["cum_usd"] == D(4000)


def test_f6_cumulative_cap_never_replenishes_until_an_operator_stage_action(tmp_path):
    path = tmp_path / "f.sqlite3"
    s = SqliteOrderStore(path)
    for i, day in enumerate((DAY1, DAY1, DAY2, DAY2)):
        s.fence_debit(_fo(f"sa-c-{i}", cost=1500, day=day), at=AT)    # 6000: the cap
    s2 = SqliteOrderStore(path)                                      # restart; fills/cancels refund nothing
    with pytest.raises(FenceRefused, match="cumulative"):
        s2.fence_debit(_fo("sa-c-x", cost=1, day=DAY3), at=AT)
    with pytest.raises(ValueError):
        s2.fence_operator(by="", at=AT, cumulative_cap=D(9000))
    s2.fence_operator(by="operator", at=AT, cumulative_cap=D(9000))
    s2.fence_debit(_fo("sa-c-4", cost=1500, day=DAY3), at=AT)
    assert SqliteOrderStore(path).fence_state()["cum_usd"] == D(7500)
    rows = s2._db.execute("SELECT client_order_id FROM entry_fence_log").fetchall()
    assert ("operator operator",) in rows and len(rows) == 6


@pytest.mark.parametrize("order,why", [
    (_fo("sa-r", buy=False), "opening longs only"),
    (_fo("sa-r", sec="OPT"), "US stock entries only"),
    (_fo("sa-r", ccy="SGD"), "US stock entries only"),
    (_fo("sa-r", cost=None), "bounded all-in cost"),
    (_fo("sa-r", day=None), "trading day is unknown"),
    (_fo("sa-r", cost=1501), "per-order cap"),
])
def test_f6_stage_2_refusals_leave_the_counters_untouched(tmp_path, order, why):
    s = SqliteOrderStore(tmp_path / "f.sqlite3")
    with pytest.raises(FenceRefused, match=why):
        s.fence_debit(order, at=AT)
    assert s.fence_state() == entry_fence.fresh_state()


def test_f6_a_corrupt_fence_state_refuses(tmp_path):
    s = SqliteOrderStore(tmp_path / "f.sqlite3")
    s._db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1, '{bad', 'x')")
    with pytest.raises(ValueError):
        s.fence_debit(_fo("sa-bad"), at=AT)


def test_f6_parallel_debits_from_two_processes_never_exceed_the_day_cap(tmp_path):
    path = tmp_path / "f.sqlite3"
    SqliteOrderStore(path)
    stores = [SqliteOrderStore(path), SqliteOrderStore(path)]
    ok: list[str] = []

    def worker(k):
        for i in range(10):
            try:
                stores[k].fence_debit(_fo(f"sa-p{k}-{i}", cost=1000, day=DAY1), at=AT)
                ok.append(f"{k}-{i}")
            except FenceRefused:
                pass
    ts = [threading.Thread(target=worker, args=(k,)) for k in (0, 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(ok) == 3 and SqliteOrderStore(path).fence_state()["day_usd"] == D(3000)
