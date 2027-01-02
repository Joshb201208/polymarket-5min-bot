"""The live request-scoped spend proof (Risk rulings, 29 Dec 2026).

One reqAccountUpdatesMulti(pinned account, model "", ledgerAndNLV=False) per refresh,
captured on its own reqId up to its own End, pinned to transport / generation / stream
incarnation, usable for 240 s from its send. Only BUYs read it: exits, stops and cancels
never do. Account updates: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
Message codes (2100): https://interactivebrokers.github.io/tws-api/message_codes.html

Synthetic accounts only (U0000001 / U0000002).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import ib_types
from tests.ibkr_mini_fake import AccountValue
from tests.test_ibkr_equity import LIVE, _gateway_marker, connected, make, own_lot, req, run, sell  # noqa: F401

real_sdk = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")

DAY = "20261124"                     # MiniIB's NOW (15:00 UTC = 10:00 New York)


def spend_rows(wallet="10000.0000", settled=f"{DAY}:10000.0000000", settled_s=None, account=LIVE):
    rows = [AccountValue(account, "$LEDGER-CashBalance", wallet, "USD"),
            AccountValue(account, "SettledCashByDate", settled, "USD"),
            AccountValue(account, "SettledCashByDate-S", settled if settled_s is None else settled_s, "USD")]
    return [r for r in rows if r.value is not None]


def gap(c) -> str:
    return c.session.entry_blocks.get("account_proof", "")


# ------------------------------------------------------------------ MiniIB: the default read


def test_a_live_refresh_sends_one_request_scoped_multi_and_proves_the_spend():
    async def go():
        ib, c = make()
        calls = []
        orig = ib.client.reqAccountUpdatesMulti

        def multi(req_id, account, model, ledger_and_nlv):
            calls.append((account, model, ledger_and_nlv))
            orig(req_id, account, model, ledger_and_nlv)
        ib.client.reqAccountUpdatesMulti = multi
        await connected(c)
        assert calls == [(LIVE, "", False)]
        assert c.session.permit is not None, c.session.entry_blocks
        p = c.spend_proof(c.now(), c._spend_read)
        assert (p.state, p.wallet, p.settled) == ("proven", Decimal("10000.0000"), Decimal("10000.0000000"))
        await c.aclose()
    run(go())


def test_a_paper_refresh_sends_no_multi():
    async def go():
        ib, c = make(accounts=("DU0000001",), pin="DU0000001", allow=False)
        calls = []
        ib.client.reqAccountUpdatesMulti = lambda *a: calls.append(a)
        await connected(c)
        assert calls == [] and c._spend_read is None
        await c.aclose()
    run(go())


@pytest.mark.parametrize("wallet,settled,settled_s,funds", [
    ("500.0000", f"{DAY}:10000.0000000", None, Decimal("300")),        # wallet - 2% NetLiq floor
    ("10000.0000", f"{DAY}:400.0000000", f"{DAY}:600.0000000", Decimal("200")),   # min of both schedules
    ("10000.0000", f"{DAY}:600.0000000", f"{DAY}:400.0000000", Decimal("200")),
    # Risk ruling C (30 Dec 2026): the measured two-date shape after a buy; the minimum of
    # every entry of both schedules (a later debit deducted, a later inflow never credited)
    ("10000.0000", f"{DAY}:600.0000000;20261125:400.0000000", None, Decimal("200")),
    ("10000.0000", f"{DAY}:400.0000000;20261125:600.0000000", None, Decimal("200")),
    ("10000.0000", f"{DAY}:900.0000000", f"{DAY}:900.0000000;20261126:400.0000000", Decimal("200")),
])
def test_the_spend_proof_only_ever_lowers_the_permit(wallet, settled, settled_s, funds):
    async def go():
        ib, c = make()
        ib.multi_values = spend_rows(wallet, settled, settled_s)
        await connected(c)
        assert c.session.permit is not None, c.session.entry_blocks
        assert c.session.permit.funds == funds
        await c.aclose()
    run(go())


@pytest.mark.parametrize("rows,why", [
    (spend_rows()[1:], "$LEDGER-CashBalance USD is missing"),
    (spend_rows()[:2], "SettledCashByDate-S USD is missing"),
    (spend_rows(wallet="10000"), "malformed"),
    (spend_rows(settled=f"{DAY}:1.0;20261125:2.0;20261126:3.0"), "one or two date and amount shape"),
    (spend_rows(settled=f"{DAY}:1.0,20261125:2.0"), "one or two date and amount shape"),
    (spend_rows(settled=f"{DAY}:1.0;20261125:2.0;"), "one or two date and amount shape"),
    (spend_rows(settled=f"{DAY}:1.0; 20261125:2.0"), "one or two date and amount shape"),
    (spend_rows(settled=f"{DAY}:1.0;{DAY}:2.0"), "not strictly increasing"),
    (spend_rows(settled=f"20261125:1.0;{DAY}:2.0"), "not strictly increasing"),
    (spend_rows(settled="20261123:1.0;20261124:2.0"), "not today"),
    (spend_rows(settled=f"{DAY}:1.0;20261131:2.0"), "not a calendar date"),
    (spend_rows(settled="20261123:10000.0"), "not today"),
    (spend_rows(settled=f"{DAY}:1e4"), "one or two date and amount shape"),
    (spend_rows() + [AccountValue(LIVE, "$LEDGER-CashBalance", "9999.0000", "USD")], "conflicting"),
    ([AccountValue(LIVE, r.tag, r.value, "BASE") for r in spend_rows()], "missing"),
])
def test_a_missing_malformed_or_conflicting_spend_row_refuses_the_permit(rows, why):
    async def go():
        ib, c = make()
        ib.multi_values = rows
        await connected(c)
        assert c.session.permit is None
        assert "spend proof" in gap(c) and why in gap(c), gap(c)
        with pytest.raises(BrokerError):
            await c.submit_order(req())
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_an_unobserved_shape_is_logged_once_with_digits_masked(caplog):
    async def go():
        ib, c = make()
        ib.multi_values = spend_rows(settled=f"{DAY}:1234.5;20261125:99.0;20261126:1.0")
        await connected(c)
        for _ in range(3):
            c.spend_proof(c.now(), c._spend_read)
        await c.aclose()
    with caplog.at_level("WARNING"):
        run(go())
    lines = [r.getMessage() for r in caplog.records if "spend proof refused" in r.getMessage()]
    assert len(lines) == 1 and "DDDDDDDD:DDDD.D;DDDDDDDD:DD.D;DDDDDDDD:D.D" in lines[0]
    assert "1234" not in lines[0] and LIVE not in lines[0]


# ------------------------------------------------------------------ freshness and pinning


def test_the_proof_is_usable_for_240_s_from_its_send():
    async def go():
        ib, c = make()
        await connected(c)
        sent = c._spend_read.sent
        assert c._spend_read.ended >= sent
        c.skip += 239.0
        assert c.spend_proof(c.now(), c._spend_read).state == "proven"
        c.skip += 2.0
        p = c.spend_proof(c.now(), c._spend_read)
        assert p.state == "refused" and "too old" in p.reason
        await c.aclose()
    run(go())


def test_a_connection_or_stream_change_after_the_read_refuses_it():
    async def go():
        ib, c = make()
        await connected(c)
        assert c.spend_proof(c.now(), c._spend_read).state == "proven"
        token = c._spend_read.token
        c._spend_read.token = (token[0], token[1] - 1, token[2])        # another generation
        assert "changed" in c.spend_proof(c.now(), c._spend_read).reason
        c._spend_read.token = (token[0] - 1, token[1], token[2])        # another transport
        assert "changed" in c.spend_proof(c.now(), c._spend_read).reason
        c._spend_read.token = (token[0], token[1], object())            # another stream incarnation
        assert "changed" in c.spend_proof(c.now(), c._spend_read).reason
        await c.aclose()
    run(go())


def test_warning_2100_on_our_own_request_is_informational_and_other_codes_refuse():
    async def go(code):
        ib, c = make()
        orig = ib.client.reqAccountUpdatesMulti

        def multi(req_id, *a):
            orig(req_id, *a)
            ib.errorEvent.emit(req_id, code, "x", None)
        ib.client.reqAccountUpdatesMulti = multi
        await connected(c)
        state = c.spend_proof(c.now(), c._spend_read).state
        await c.aclose()
        return state, c.session.permit is not None
    assert run(go(2100)) == ("proven", True)
    assert run(go(10197)) == ("refused", False)


# ------------------------------------------------------------------ BUY only, never protective


def test_a_failed_multi_blocks_buys_only_exits_stops_and_cancels_still_go():
    async def go():
        ib, c = make()
        own_lot(c, ib, 3)
        ib.multi_answers = False                  # the Multi End never arrives: timeout
        await connected(c)
        assert c.session.permit is None and "spend proof" in gap(c), gap(c)
        with pytest.raises(BrokerError):
            await c.submit_order(req(client_order_id="sa-open-1"))
        assert ib.placed == []
        stop = await c.submit_order(sell(1, cid="sa-stop-1", typ="stop", time_in_force="gtc"))
        await c.cancel_order(stop.id)
        assert ib.cancelled
        await c.submit_order(sell(1, cid="sa-exit-1"))
        assert len(ib.placed) == 2
        await c.aclose()
    run(go())


def test_a_proven_negative_wallet_holds_entries_and_pages_but_exits_go():
    async def go():
        ib, c = make()
        alerts = []
        c.session.alert = lambda *a: alerts.append(a)
        own_lot(c, ib, 1)
        ib.multi_values = spend_rows(wallet="-5.0000")
        await connected(c)
        assert c.spend_proof(c.now(), c._spend_read).state == "negative"
        assert "spend_negative" in c.session.entry_blocks
        assert any("negative USD" in str(a) for a in alerts), alerts
        with pytest.raises(BrokerError):
            await c.submit_order(req(client_order_id="sa-open-1"))
        await c.submit_order(sell(1, cid="sa-exit-1"))
        assert len(ib.placed) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("settled,settled_s", [
    (None, f"{DAY}:-1.0000000"),
    # Risk ruling C (30 Dec 2026): a negative entry of a valid two-date schedule, in either
    # schedule, today or later, is proven negative
    (f"{DAY}:10.0000000;20261125:-1.0000000", None),
    (f"{DAY}:10.0000000", f"{DAY}:-1.0000000;20261125:10.0000000"),
])
def test_a_proven_negative_settled_schedule_is_negative(settled, settled_s):
    async def go():
        ib, c = make()
        ib.multi_values = spend_rows(settled=settled or f"{DAY}:10000.0000000", settled_s=settled_s)
        await connected(c)
        assert c.spend_proof(c.now(), c._spend_read).state == "negative"
        assert "spend_negative" in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_a_proven_negative_latches_durably_until_an_operator_clears_it(tmp_path):
    """Lead 29 Dec 2026: the latch row is written before the page, one page, entry-only;
    a restart with a POSITIVE wallet stays refused; only the operator clear resumes."""
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    async def up(wallet, alerts):
        ib, c = make()
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        rows_at_page = []
        c.session.alert = lambda *a: (alerts.append(a), rows_at_page.append(c.orders.spend_negative_open()))
        own_lot(c, ib, 2)
        ib.multi_values = spend_rows(wallet=wallet)
        await connected(c)
        return ib, c, rows_at_page

    async def go():
        alerts = []
        ib, c, rows_at_page = await up("-5.0000", alerts)
        latched = c.orders.spend_negative_open()
        assert len(latched) == 1 and latched[0][1] == "spend proof: proven negative USD wallet"
        pages = [a for a in alerts if a[1] == "IBKR proven negative USD"]
        assert len(pages) == 1 and rows_at_page[0], (alerts, rows_at_page)  # written before the page
        c.skip += 6
        await c.get_account()                                     # still negative: no second row, no page
        assert len(c.orders.spend_negative_open()) == 1
        assert len([a for a in alerts if a[1] == "IBKR proven negative USD"]) == 1
        await c.aclose()

        alerts2 = []
        ib2, c2, _ = await up("10000.0000", alerts2)            # restart, positive reading
        assert c2.spend_proof(c2.now(), c2._spend_read).state == "proven"
        assert c2.session.permit is None and "spend_negative latched" in gap(c2), gap(c2)
        with pytest.raises(BrokerError):
            await c2.submit_order(req(client_order_id="sa-open-1"))
        stop = await c2.submit_order(sell(1, cid="sa-stop-1", typ="stop", time_in_force="gtc"))
        await c2.cancel_order(stop.id)
        await c2.submit_order(sell(1, cid="sa-exit-1"))
        assert len(ib2.placed) == 2 and ib2.cancelled
        with pytest.raises(ValueError):
            c2.clear_spend_negative(by=" ")
        assert c2.clear_spend_negative(by="operator") == 1
        c2.skip += 6
        await c2.get_account()
        assert c2.session.permit is not None, c2.session.entry_blocks
        await c2.aclose()
    run(go())


@pytest.mark.parametrize("rows", [spend_rows()[1:], spend_rows(wallet="-5"), spend_rows(settled=f"{DAY}:-1;x"),
                                  spend_rows(settled=f"{DAY}:1.0;20261125:-1.0;20261126:1.0"),
                                  spend_rows(settled=f"20261125:-1.0;{DAY}:1.0")])
def test_a_refused_reading_never_latches_spend_negative(tmp_path, rows):
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    async def go():
        ib, c = make()
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        ib.multi_values = rows
        await connected(c)
        assert c.spend_proof(c.now(), c._spend_read).state == "refused"
        assert c.orders.spend_negative_open() == [] and "spend_negative" not in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_stage2_settled_cash_comes_from_the_spend_proof_when_live():
    from stock_agent.ibkr import stage2_risk

    async def go(rows):
        ib, c = make()
        if rows is not None:
            ib.multi_values = rows
        await connected(c)
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go(spend_rows(wallet="700.0000")))
    assert snap.settled_usd == Decimal("700.0000") and not [g for g in snap.gaps if "Settled" in g], snap.gaps
    snap = run(go(spend_rows()[:2]))
    assert snap.settled_usd is None and any("spend proof" in g for g in snap.gaps), snap.gaps


def test_stage2_snapshot_is_held_by_the_durable_spend_negative_latch():
    from stock_agent.ibkr import stage2_risk

    async def go():
        ib, c = make()
        c.orders.latch_spend_negative("spend_negative:t", "spend proof: proven negative USD wallet",
                                      at=datetime.now(timezone.utc))
        await connected(c)
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go())
    assert snap.settled_usd == Decimal("10000.0000")
    assert any("spend_negative latched" in g for g in snap.gaps), snap.gaps


# ------------------------------------------------------------------ the wire double (real SDK)


def _marker(d: Path) -> str:
    (d / "mode").write_text("write_enabled\n")
    return str(d / "mode")


def _noon_shift() -> float:
    """Seconds from now to 15:00 UTC today: the measured schedule date must be today in
    both UTC and New York, so the wire tests run at a fixed, unambiguous hour."""
    now = datetime.now(timezone.utc)
    return (now.replace(hour=15, minute=0, second=0, microsecond=0) - now).total_seconds()


def _wire(tmp_path, **gw_kw):
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.ib_api import make_ib
    from stock_agent.ibkr.session import IbkrSettings
    from tests.fakes.gateway_wire import WireGateway
    from tests.test_ibkr_equity import PersistentStore

    async def go():
        shift = _noon_shift()
        gw = WireGateway(read_only_api=False, completed_answers=True, clock_offset_s=shift, **gw_kw)
        await gw.start()
        s = IbkrSettings(host="127.0.0.1", port=gw.port, account="U0000001", allow_live=True,
                         gateway_mode_file=_marker(tmp_path), expected_regime="margin_no_borrow",
                         entry_stage=3, connect_timeout=4, request_timeout=2)
        c = IbkrClient(ib=make_ib(), settings=s, order_store=PersistentStore(), poll_s=0.01,
                       clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=shift))
        try:
            await asyncio.wait_for(c.connect(), 30)
            try:
                await asyncio.wait_for(c.get_account(), 30)
            except Exception:  # noqa: BLE001 - an unproven account may refuse the read
                pass
            proof = c.spend_proof(c.now(), c._spend_read)
            out = (c.session.permit, proof, dict(c.session.entry_blocks), gw.conns[0], c._spend_read)
            assert not gw.conns[0].order_calls and not gw.conns[0].unknown
            return out
        finally:
            await c.aclose()
            await gw.stop()
    return asyncio.run(go())


@real_sdk
def test_wire_default_multi_proves_the_spend_and_2100_after_the_cancel_is_not_an_error(tmp_path):
    permit, proof, blocks, conn, read = _wire(tmp_path)
    assert permit is not None, blocks
    assert proof.state == "proven" and proof.wallet == Decimal("10000.0000"), proof
    assert conn.multi[read.req_id] == ("U0000001", False)       # pinned account, ledgerAndNLV False
    assert read.req_id in conn.multi_cancelled                  # our read is cancelled; 2100 follows


@real_sdk
@pytest.mark.parametrize("kw", [dict(multi_foreign_rows=True), dict(multi_late_rows=True)])
def test_wire_rows_on_other_request_ids_or_after_the_end_are_ignored(tmp_path, kw):
    permit, proof, blocks, _, _ = _wire(tmp_path, **kw)
    assert permit is not None and proof.state == "proven", (proof, blocks)
    assert proof.wallet == Decimal("10000.0000")


@real_sdk
@pytest.mark.parametrize("kw,why", [
    (dict(multi_drop_end=True), "failed"),
    (dict(multi_end_delay_s=3.0), "failed"),
    (dict(multi_bad_row="account"), "another account or a model"),
    (dict(multi_bad_row="model"), "another account or a model"),
    (dict(multi_settled="20261229:1.0000000;20261230:2.0000000;20261231:3.0000000"), "date and amount shape"),
    (dict(multi_settled="1e4"), "date and amount shape"),
    (dict(multi_omit="$LEDGER-CashBalance"), "missing"),
    (dict(multi_omit="SettledCashByDate-S"), "missing"),
    (dict(multi_conflict="SettledCashByDate"), "conflicting"),
    (dict(multi_conflict="$LEDGER-CashBalance"), "conflicting"),
])
def test_wire_a_bad_multi_answer_refuses_the_permit(tmp_path, kw, why):
    permit, proof, blocks, _, _ = _wire(tmp_path, **kw)
    assert permit is None and proof.state == "refused", (proof, blocks)
    assert why in proof.reason and "spend proof" in blocks.get("account_proof", ""), (proof, blocks)


# ------------------------------------------------------------------ Risk S2: own bundle, re-checked


def test_a_concurrent_second_refresh_cannot_swap_the_first_refreshs_spend_proof():
    async def go():
        ib, c = make()
        ib.multi_values = spend_rows("500.0000")             # this refresh's own read: funds 300
        await connected(c)
        assert c.session.permit is not None and c.session.permit.funds == Decimal("300")
        orig = c._check_clock_proven

        async def clock_then_a_second_refresh():
            ib.multi_values = spend_rows()                   # the other refresh reads 10000
            await c._account_bundle()
            ib.multi_values = spend_rows("500.0000")
            return await orig()
        c._check_clock_proven = clock_then_a_second_refresh
        await c.get_account()
        assert c._spend_read.rows and c.session.permit is not None, c.session.entry_blocks
        assert c.session.permit.funds == Decimal("300")      # never the other refresh's 10000
        await c.aclose()
    run(go())


@pytest.mark.parametrize("change,why", [
    ("age", "too old"),
    ("token", "changed since the account read"),
])
def test_a_spend_proof_that_ages_or_changes_during_the_later_awaits_issues_no_buy(change, why):
    async def go():
        ib, c = make()
        await connected(c)
        assert c.session.permit is not None
        orig = c._permit_budget

        async def budget_then_change(at):
            out = await orig(at)                             # the last await of the refresh
            if change == "age":
                c._spend_read.sent -= 241.0                  # this refresh's own read, now 241 s old
            else:
                t = c._spend_read.token
                c._spend_read.token = (t[0], t[1], object())     # another stream incarnation
            return out
        c._permit_budget = budget_then_change
        await c.get_account()
        assert c.session.permit is None
        assert "spend proof" in gap(c) and why in gap(c), gap(c)
        with pytest.raises(BrokerError):
            await c.submit_order(req(client_order_id="sa-open-s2"))
        assert ib.placed == []
        await c.aclose()
    run(go())


def test_stage2_uses_its_own_multi_read_and_re_checks_it_after_its_last_await():
    from stock_agent.ibkr import stage2_risk

    async def go(change):
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        orig_clock, orig_open = c._check_clock_proven, c._refresh_open

        async def clock_then_a_second_refresh():
            ib.multi_values = spend_rows()                   # the other refresh reads 10000
            await c._account_bundle()
            return await orig_clock()

        async def open_then_age():
            out = await orig_open()                          # the snapshot's last await
            c._spend_read.sent -= 241.0
            return out
        if change == "swap":
            c._check_clock_proven = clock_then_a_second_refresh
        else:
            c._refresh_open = open_then_age
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go("swap"))
    assert snap.settled_usd == Decimal("700.0000"), snap
    snap = run(go("age"))
    assert snap.settled_usd is None and any("too old" in g for g in snap.gaps), snap.gaps


# ------------------------------------------------------------------ Risk S1: live hold release


def test_a_live_fill_hold_stays_until_the_multi_wallet_and_settled_both_show_the_debit():
    from tests.ibkr_mini_fake import CommissionReport, Position
    from tests.test_ibkr_entry_permit import _connected, _rows, stock

    async def go():
        ib, c = await _connected()                           # 2 own shares
        await c.get_account()                                # baseline: wallet and settled 10000
        assert c.session.permit.funds == Decimal("9800")
        await c.submit_order(req(qty=100, limit_price=50.0, client_order_id="sa-s1-a"))
        f = ib.fill(ib._trades[-1], 100, 50.0, "0000e.01")
        c._journal(f)
        c._on_commission(None, f, CommissionReport("0000e.01", 1.0, "USD"))
        c.skip += 6
        ib.positions = [Position(LIVE, stock(), 102, 5080.0 / 102)]
        ib.summary_values = _rows(TotalCashValue="4999", GrossPositionValue="5000", SettledCash="4999")
        held = c.holds.held()
        for wallet, settled in (("10000.0000", "10000.0000000"),      # the Multi unchanged
                                ("4999.0000", "10000.0000000"),       # the wallet only
                                ("10000.0000", "4999.0000000")):      # the settled cash only
            ib.multi_values = spend_rows(wallet, f"{DAY}:{settled}")
            await c.get_account()
            assert c.holds.execs and c.holds.held() == held == Decimal(5001)
            assert c.session.permit is None and "no funds" in gap(c), gap(c)   # counted twice: no room
            with pytest.raises(BrokerError):                 # BUY room did not grow by the fill
                await c.submit_order(req(qty=100, limit_price=50.0, client_order_id=f"sa-s1-{wallet[:2]}{settled[:2]}"))
        assert len(ib.placed) == 1
        ib.multi_values = spend_rows("4999.0000", f"{DAY}:4999.0000000")   # both show the debit
        await c.get_account()
        assert not c.holds.execs and c.session.permit.funds == Decimal("4799")
        await c.aclose()
    run(go())


def test_execbook_live_never_treats_unknown_multi_cash_as_covered_and_paper_is_unchanged():
    from stock_agent.ibkr.entry_permit import ExecBook

    def book(live, wallet0, settled0):
        b = ExecBook(fee_minimum=Decimal(1))
        b.cover(cash=Decimal(10000), positions={5: Decimal(0)}, sent=1.0, gpv=Decimal(0),
                settled=settled0, wallet=wallet0, live=live)
        b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
        b.commission("0000a.01", "1", received=2.0)
        return b

    def after(b, live, wallet, settled):
        b.cover(cash=Decimal(8999), positions={5: Decimal(10)}, sent=4.0, gpv=Decimal(1000),
                settled=settled, wallet=wallet, live=live)
        return b.held()
    for w0, s0, w, s in ((None, None, None, None), (Decimal(10000), None, Decimal(8999), None),
                         (None, Decimal(10000), None, Decimal(8999)),
                         (Decimal(10000), Decimal(10000), Decimal(8999), Decimal(10000)),
                         (Decimal(10000), Decimal(10000), Decimal(10000), Decimal(8999))):
        assert after(book(True, w0, s0), True, w, s) == Decimal(1001), (w0, s0, w, s)
    assert after(book(True, Decimal(10000), Decimal(10000)), True, Decimal(8999), Decimal(8999)) == 0
    assert after(book(False, None, None), False, None, None) == 0          # paper: None/None as before


def test_execbook_an_older_dump_without_a_wallet_loads_and_keeps_a_live_hold():
    import json

    from stock_agent.ibkr.entry_permit import ExecBook
    b = ExecBook(fee_minimum=Decimal(1))
    b.cover(cash=Decimal(10000), positions={5: Decimal(0)}, sent=1.0, gpv=Decimal(0), settled=Decimal(10000),
            wallet=Decimal(10000), live=True)
    b.record("0000a.01", "BOT", 10, 100, received=2.0, con=5)
    b.commission("0000a.01", "1", received=2.0)
    j = json.loads(b.dump(3.0))
    j["baseline"] = j["baseline"][:5]                     # the format before the wallet was kept
    old = ExecBook(fee_minimum=Decimal(1))
    old.load(json.dumps(j), 3.0)
    assert old.baseline[5] is None
    old.cover(cash=Decimal(8999), positions={5: Decimal(10)}, sent=4.0, gpv=Decimal(1000),
              settled=Decimal(8999), wallet=Decimal(8999), live=True)
    assert old.held() == Decimal(1001)                    # unknown baseline wallet: never covered live


# ------------------------------------------------------------------ Risk S5: the final Stage 2 cap


def _s5_reserve(tmp_path, cost, **terms):
    import dataclasses as dc

    from stock_agent.ibkr.orders_store import SqliteOrderStore
    from tests import test_ibkr_stage2_risk as t2
    store = SqliteOrderStore(tmp_path / f"s5-{len(list(tmp_path.iterdir()))}.sqlite3")
    try:
        t2.baseline(store)                                  # as t2's open_store fixture
        t2.reserve(store, t2.order("first", 400))
        t2.settle_first(store)
        # lead PDT rulings: one Stage 2 entry per New York session, so the live order is the
        # next session's, with its own baseline and synthetic PDT inputs that pass
        t2.baseline(store, t2.DAY2)
        o = t2.order("s5", cost, day=t2.DAY2)
        base = dict(live=True, wallet_usd=Decimal(10000), cash_usd=Decimal(10000), holds=Decimal(0),
                    pdt=t2.pdt_ok(t2.DAY2))
        s = t2.snap(at=o.at - timedelta(seconds=10), settled=terms.pop("settled", Decimal(10000)),
                    gross=terms.pop("gross", Decimal(0)))
        t2.reserve(store, o, dc.replace(s, **(base | terms)))
        return "reserved"
    except Exception as e:  # noqa: BLE001 - the refusal text is the result
        return str(e)
    finally:
        store.close()


@pytest.mark.parametrize("low,edge", [
    ({"wallet_usd": Decimal(899)}, {"wallet_usd": Decimal(900)}),
    ({"cash_usd": Decimal(899)}, {"cash_usd": Decimal(900)}),
    ({"settled": Decimal(899)}, {"settled": Decimal(900)}),
    # 0.98 x 10000 - 4000 = 5800 governs: the other terms would leave 10000 - hold = 5099. (The
    # envelope's gross cap, <= 0.50 x NetLiq, already implies this term without a hold.)
    ({"gross": Decimal(4000), "holds": Decimal(4901)}, {"gross": Decimal(4000), "holds": Decimal(4900)}),
    ({"holds": Decimal(8901)}, {"holds": Decimal(8900)}),     # an own-fill hold against min = 9800
])
def test_the_final_stage2_bundle_governs_when_lower_than_the_permit_on_each_term(tmp_path, low, edge):
    assert _s5_reserve(tmp_path, 900) == "reserved"         # the permit's (high) room: all 10000
    assert "final account bundle" in _s5_reserve(tmp_path, 900, **low) or "settled USD" in _s5_reserve(
        tmp_path, 900, **low), low
    assert _s5_reserve(tmp_path, 900, **edge) == "reserved", edge   # exactly 900 of room covers 900


@pytest.mark.parametrize("missing", ["wallet_usd", "cash_usd", "holds"])
def test_the_final_stage2_bundle_refuses_an_unknown_term(tmp_path, missing):
    assert "unknown" in _s5_reserve(tmp_path, 900, **{missing: None})


def test_stage2_snapshot_carries_its_own_wallet_cash_and_holds_when_live():
    from stock_agent.ibkr import stage2_risk

    async def go():
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go())
    assert (snap.live, snap.wallet_usd, snap.holds) == (True, Decimal("700.0000"), Decimal(0)), snap
    assert snap.cash_usd is not None


# ------------------------------------------------------------------ Risk S3a: callback family


def test_a_summary_end_or_row_on_the_multis_request_id_never_ends_or_feeds_the_multi():
    from types import SimpleNamespace

    from stock_agent.ibkr.account_proof import RequestRows

    async def go():
        seen = []
        wrapper = SimpleNamespace(
            accountSummary=lambda *a: seen.append(("summary", a)), accountSummaryEnd=lambda r: seen.append(("end", r)),
            accountUpdateMulti=lambda *a: seen.append(("multi", a)),
            accountUpdateMultiEnd=lambda r: seen.append(("mend", r)))
        rows = RequestRows(lambda: LIVE)
        rows.install(wrapper)
        multi = rows.open(7, 1, "multi")
        summ = rows.open(8, 1, "summary")
        wrapper.accountSummary(7, LIVE, "$LEDGER-CashBalance", "1.0000", "USD")     # the other family
        wrapper.accountSummaryEnd(7)
        assert not multi.ended and multi.rows == {}
        wrapper.accountUpdateMulti(8, LIVE, "", "NetLiquidation", "1.00", "USD")    # the other family
        wrapper.accountUpdateMultiEnd(8)
        assert not summ.ended and summ.rows == {}
        wrapper.accountUpdateMulti(7, LIVE, "", "$LEDGER-CashBalance", "500.0000", "USD")
        wrapper.accountUpdateMultiEnd(7)
        wrapper.accountSummary(8, LIVE, "NetLiquidation", "10000.00", "USD")
        wrapper.accountSummaryEnd(8)
        assert multi.ended and list(multi.rows) == [("$LEDGER-CashBalance", "USD")]
        assert multi.rows[("$LEDGER-CashBalance", "USD")].value == "500.0000"
        assert summ.ended and list(summ.rows) == [("NetLiquidation", "USD")]
        assert rows.discarded == 2 and not multi.foreign and not summ.foreign
        with pytest.raises(ValueError):
            rows.open(9, 1, "other")
    run(go())


def test_a_summary_end_on_the_multis_request_id_does_not_end_the_live_spend_read():
    async def go():
        ib, c = make()
        orig = ib.client.reqAccountUpdatesMulti

        def multi(req_id, *a):
            ib.wrapper.accountSummaryEnd(req_id)              # an End of the other family first
            orig(req_id, *a)
        ib.client.reqAccountUpdatesMulti = multi
        await connected(c)
        p = c.spend_proof(c.now(), c._spend_read)
        assert p.state == "proven" and c._spend_read.rows, (p, c.session.entry_blocks)
        await c.aclose()
    run(go())


def test_a_negative_wallet_with_the_schedules_omitted_latches_spend_negative():
    async def go():
        ib, c = make()
        ib.multi_values = [AccountValue(LIVE, "$LEDGER-CashBalance", "-5.0000", "USD")]   # Risk S3b
        await connected(c)
        assert c.session.permit is None and "spend_negative" in c.session.entry_blocks
        assert len(c.orders.spend_negative_open()) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("tag", ["SettledCashByDate", "SettledCashByDate-S"])
def test_one_negative_schedule_with_the_wallet_and_partner_omitted_latches_spend_negative(tag):
    async def go():
        ib, c = make()
        ib.multi_values = [AccountValue(LIVE, tag, f"{DAY}:-5.0000000", "USD")]   # Risk T3
        await connected(c)
        assert c.session.permit is None and "spend_negative" in c.session.entry_blocks
        assert len(c.orders.spend_negative_open()) == 1
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ Risk T1/T2: final bundle


def test_a_conflicting_pinned_tcv_in_the_final_stage2_summary_is_refused():
    """Risk T1 (29 Dec 2026): TotalCashValue delivered lower then higher on the pinned
    account in the final summary: the capture keeps the last (higher) value, so the
    final bundle must refuse on the conflict itself."""
    from stock_agent.ibkr import stage2_risk

    async def go():
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        rows = list(ib.values if ib.summary_values is None else ib.summary_values)
        i = next(k for k, v in enumerate(rows) if v.tag == "TotalCashValue" and v.currency == "USD")
        low = AccountValue(rows[i].account, "TotalCashValue", str(Decimal(rows[i].value) - 500), "USD")
        ib.summary_values = rows[:i] + [low] + rows[i:]        # lower first, then the higher one
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go())
    assert any("final account summary: contradictory duplicate rows" in g for g in snap.gaps), snap.gaps


def test_a_negative_gpv_in_the_final_stage2_summary_is_refused():
    from stock_agent.ibkr import stage2_risk

    async def go():
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        rows = list(ib.values if ib.summary_values is None else ib.summary_values)
        ib.summary_values = [AccountValue(v.account, v.tag, "-1.00", v.currency)
                             if v.tag == "GrossPositionValue" and v.currency == "USD" else v for v in rows]
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go())
    assert "GrossPositionValue is negative" in snap.gaps, snap.gaps


def test_stage2_reads_the_hold_book_after_its_last_read_and_refuses_a_capital_event_during_it():
    """Risk T2 (29 Dec 2026): holds sampled after the positions/open-orders reads, and the
    snapshot is bound to its starting capital epoch across every await."""
    from stock_agent.ibkr import stage2_risk

    async def go(event):
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        orig_open = c._refresh_open

        async def open_then_a_fill():
            out = await orig_open()                          # the snapshot's last read
            c._hold_book().record("0000t2.01", "BOT", 10, 50.0, c.session._mono(), "sa-t2", con=1)
            if event:
                c._capital_event("t2 test fill", callback=True)
            return out
        c._refresh_open = open_then_a_fill
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap
    snap = run(go(False))
    assert snap.holds is not None and snap.holds >= Decimal(500), snap      # the late fill is held
    assert not any("capital event" in g for g in snap.gaps), snap.gaps
    snap = run(go(True))
    assert "a capital event arrived during the Stage 2 snapshot" in snap.gaps, snap.gaps


def _t4_client_with_a_trip_spy(ib, c, *, durable):
    calls = {"trip": 0, "cancel": 0, "latch": 0}

    def trip(**kw):
        calls["trip"] += 1
        return {"tripped": True, "new_trip": True}

    def latch(day):
        calls["latch"] += 1
        return {"session": day.isoformat(), "tripped_at": "2026-11-24T15:00:00+00:00" if durable else None}

    async def cancel(reason):
        calls["cancel"] += 1
    c.orders.s2_send_trip, c.orders.s2_latch, c.cancel_working_entries = trip, latch, cancel
    rows = list(ib.values if ib.summary_values is None else ib.summary_values)
    i = next(k for k, v in enumerate(rows) if v.tag == "NetLiquidation" and v.currency == "USD")
    high = AccountValue(rows[i].account, "NetLiquidation", str(Decimal(rows[i].value) * 2), "USD")
    low = AccountValue(rows[i].account, "NetLiquidation", "1.00", "USD")    # positive, far below any baseline
    calls["orig"] = ib.summary_values
    ib.summary_values = rows[:i] + [high, low] + rows[i + 1:]             # high then low: the last one stays
    return calls


@pytest.mark.parametrize("durable", [False, True])
def test_a_rejected_final_summary_creates_no_loss_trip_and_only_retries_an_existing_ones_cancel(durable):
    """Risk T4 (29 Dec 2026): a conflicting high->low positive NetLiquidation with a proven
    clock cannot create a durable loss trip or cancel; an already durable trip still has its
    cancel retried. Entries stay refused by the T1 gap."""
    from stock_agent.ibkr import stage2_risk

    async def go():
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        calls = _t4_client_with_a_trip_spy(ib, c, durable=durable)
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap, calls
    snap, calls = run(go())
    assert "the gateway clock is not proven for this snapshot" not in snap.gaps       # the clock is proven
    assert any("contradictory duplicate rows" in g for g in snap.gaps), snap.gaps
    assert calls["trip"] == 0
    assert (calls["latch"], calls["cancel"]) == (1, 1 if durable else 0)


def test_a_coherent_live_summary_still_measures_the_send_time_trip():
    from stock_agent.ibkr import stage2_risk

    async def go():
        ib, c = make()
        ib.multi_values = spend_rows("700.0000")
        await connected(c)
        calls = _t4_client_with_a_trip_spy(ib, c, durable=False)
        ib.summary_values = calls.pop("orig")                            # back to one coherent summary
        snap = await stage2_risk.snapshot(c)
        await c.aclose()
        return snap, calls
    snap, calls = run(go())
    assert not any("final account summary" in g for g in snap.gaps), snap.gaps
    assert (calls["trip"], calls["cancel"]) == (1, 1)
